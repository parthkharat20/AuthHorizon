# ETH Zurich SSRF Research Selection & Locked Specification: `Split-Link` (Formal Protocol Analysis & Conformance for Deferred Split-Capture Payments)

**Author:** Parth Bhagwat Kharat (3rd-Year B.E. Computer Engineering, SPPU Pune)  
**Target:** ETH Zurich Student Summer Research Fellowship (SSRF) 2027 — Primary Area: **Information Security**  
**Date Locked:** **2 Dec 2026** | **Hard Code & Proof Freeze:** **10 Dec 2026** (`9` working days: `2–10 Dec`) | **SiROP Application Target:** **14 Dec 2026** (Official deadline: `16 Dec 2026, 13:00 CET`)  
**Frozen Engineering Artifact:** `v0-hackathon` (`500afad`) — `10/10 EXPLOITED` baseline in [`results/baseline.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/baseline.json); live PayPal sandbox trace in [`evidence/paypal-sandbox-run.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/evidence/paypal-sandbox-run.json); `main` at `ae8ee32` (`91 passed in 0.55s`).  
**Hard Portfolio Boundary:** `paygate-bench` (AI-agent prompt injection defense) remains completely separate and untouched. `AuthHorizon` is scoped strictly to **cryptographic payment protocols, formal verification, and systems security**.

---

## 1. End-to-End ETH Zurich Research Calibration (Why the Initial Draft Was Rejected)

Our earlier brainstorm draft (`M0–M3` protocol hardening + `v0` exploit replay) was discarded because it evaluated **self-authored bugs inside one hackathon app**—making it software quality engineering rather than generalizable Information Security research. To reach ETH Zurich D-INFK research caliber within `9` days (`2–10 Dec`), we mapped active ETH InfoSec/SysSec projects (`infsec.ethz.ch`, `syssec.ethz.ch`, `ethz.ch`) against recent top-venue security literature:

### A. Active ETH Information Security & Systems Alignment
* **Prof. David Basin (Information Security Group):** Symbolic security protocol analysis using the **Tamarin Prover** (*Getting Chip Card Payments Right*, `FM 2024`, analyzing EMV C8 MAC bindings and practical PIN-bypass/brand-mixup attacks; cyclic protocol proofs in *Looping for Good*, `ACM CCS 2025` Distinguished Paper Award; OpenID / FAPI 2.0 protocol modeling), bridging **formal protocol specifications to real verified implementations** (formally verified SCION router in Go, `ACM CCS 2025`; `exact title/authors TODO-VERIFY`), and temporal log compliance monitoring (`MonPoly`/`VeriMon`).
* **Prof. Srdjan Čapkun (System Security Group):** Real-world payment system security (*PURE: Payments with UWB Relay-Protection*, `USENIX Security 2024`) and cross-institutional / post-authorization financial fraud mitigation (**ZISC / Swissquote** and **ZISC / ZKB** Authorized Push Payment research initiatives, `2026`).
* **Prof. Shweta Shinde (Secure & Trustworthy Systems Group):** Software/system verification eliminating bug classes at trust boundaries (`2026` SSRF spotlight fellow Nicoleta Dobrică worked in her group on verified/"bug-free" systems).
* **Portfolio Complementarity (`Zero Redundancy`):** Because `paygate-bench` already addresses Prof. Florian Tramèr's SPY Lab domain (indirect prompt injection in tool-using agents), positioning `AuthHorizon` squarely under **Basin / Čapkun / Shinde** (formal protocol verification + deferred payment consistency) gives the SSRF application two orthogonal, non-overlapping security pillars.

---

## 2. Literature & Real-World Ecosystem Audit (External Gap Proof)

*(Every paper cited below was verified from retrieved summaries in this session; missing bibliographic fields are explicitly tagged `TODO-VERIFY`.)*

### A. What Existing Payment & Consent Verification Research Covers
1. **Checkout & Instant Settlement Protocols:**
   * **EMV Chip Cards (`FM 2024`):** Basin, Hofmeier *(given name TODO-VERIFY)*, Sasse, Toro-Pozo formalized the EMV C8 kernel in **Tamarin**, surfacing structural authentication and PIN/mixup flaws.
   * **OAuth 2.0 Web Model (`ACM CCS 2016`):** Fett, Küsters, Schmitz uncovered structural Mix-Up and state-binding vulnerabilities across multi-party web redirects.
   * **Open Banking / PSD2 APIs:** Modesti, Freitas, Shotomiwa, Almehrej analyzed UK/EU Open Banking PSD2 protocols using **ProVerif/OFMC** *(exact venue/year TODO-VERIFY)*.
   * **Agentic One-Shot Payments (`arXiv:2609.00060`, Sept 2026):** Ke Jiang, Mohan Yu, Yuan Chang, Mohit Kumar Jangid, Jianyu Niu, Cong Wang, Yinqian Zhang formalized **x402, MPP, ACP, and AP2** in **Tamarin** across `86` verification cases, finding `40` missing cross-stage bindings during single-checkout authorization and immediate execution.
   * **Step-Up Approval Effect Binding (`arXiv:2610.21063`, Oct 2026):** Kodathala, Pollishetty, Cargill built **ASU** (`53` Tamarin lemmas, `github.com/Sports-Vision-Inc/agent-step-up`) proving WebAuthn effect binding stops **single-action** human-approval parameter substitution (`AP2` / `MCP elicitation`).
2. **Real-World E-Commerce & SDK Bugs:**
   * **Cashier-as-a-Service (`IEEE S&P 2011`):** Wang, Chen, Wang, Qadeer proved merchant-PSP-browser state disagreement enables free shopping and receipt replay.
   * **Guidance & Integration Flaws (`USENIX Security 2019`):** Chen et al. (*Devils in the Guidance*) showed payment aggregators drop critical security parameters between PSP specs and merchant code.
   * **Digital Wallets (`USENIX Security 2024`):** Anwar, Hussain, Raza (*In Wallet We Trust*) exposed unconditional trust assumptions allowing bypasses even after card lock.
   * **Live Ecosystem Failures (`2024–2026`):** `Sylius Mollie Plugin CVE-2026-68500` (payment-to-order binding failure), `Medusa v2` partial-capture rounding trapping fulfillment state, and `Kill Bill` local TTL timeout transitioning orders to canceled without issuing upstream PSP voids.

### B. The Unsolved Protocol Paradox We Discovered
Look at the structural contradiction between **real financial regulation** and **modern Payment Service Provider (`PSP`) APIs** for split-shipment / backordered commerce:

1. **EU PSD2 RTS Article 5 (`Dynamic Linking`)** requires remote payment authentication tokens to cryptographically commit to exact **`(amount, payee)`** at checkout (`What You See Is What You Sign`).
2. **US FTC 16 CFR Part 435 (`Mail, Internet, or Telephone Order Merchandise Rule`)** + **PayPal Orders/Payments v2 / Stripe Manual Capture** break single-shot dynamic linking after checkout:
   * A buyer authorizes `$90` across multiple SKUs (`auth_0`, valid `29` days with a `3`-day PayPal honor window).
   * Partial shipment #1 captures `$60`, leaving unshipped items backordered.
   * If the honor period lapses, the merchant calls `POST /v2/payments/authorizations/{auth_0}/reauthorize`, **minting a brand-new `auth_1 != auth_0`**.
   * If remaining stock substitutes (`SWAP`: `$30 -> $25`) or shipment slips, **FTC 435 enforces asymmetric time-tier consent rules**: an *initial* definite delay `<=30` days allows opt-out continuation past notice deadline $T_{\text{dead}}$, whereas delays **`>30` days**, **indefinite delays**, or **any secondary delay** forbid silence-as-consent and legally mandate express affirmative buyer consent or prompt auto-refund/void.
3. **Observed PSP Visibility Blindness:** Inspecting our real captured PayPal Sandbox JSON ([`evidence/paypal-sandbox-run.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/evidence/paypal-sandbox-run.json)) alongside `paypal/paypal-rest-api-specifications` issues confirms the PSP sees **only currency totals** (`amount: "90.00"`, `status`, `expiration_time`—not even returning `remaining_amount` in `GET /authorizations/{id}`). The PSP has **zero cryptographic awareness** of which line-item `$60`/`$25` settles, whether a `/reauthorize` chain still descends from buyer checkout `auth_0`, whether FTC `>30d`/round-2 opt-in was obtained, or whether a merchant later truncates consent logs before a dispute!

**Gap Statement:** *To my knowledge, after searching Tamarin, ProVerif, Z3, 3DS2/PSD2 dynamic linking, fair-exchange, and agent payment verification queries (`arXiv:2609.00060`, `arXiv:2610.21063`, `EMV C8 FM 2024`, Open Banking Modesti et al.), I found no prior work that formally models multi-stage deferred split-capture with `/reauthorize` chaining, post-auth item substitution, and two-tier (`opt-out <=30d` vs `mandatory opt-in >30d/round>=2`) consent deadlines—or proves symbolic counterexample attacks on standard CaaS deferred flows alongside an executable, bilateral non-equivocating protocol.*

---

## 3. External Candidate Directions Evaluated Before Locking

We evaluated three genuinely external-world paradigms grounded in the search above:

| Candidate Paradigm | Core Research Focus | Real Gap & Strengths | Rejection / Selection Reason |
| :--- | :--- | :--- | :--- |
| **Option A (`Split-Link` — LOCKED)** | Formal symbolic verification (**Tamarin Prover** + bounded **Z3**) of deferred split-capture, `/reauthorize` continuity, & FTC-435/PSD2 consent binding + executable conformance implementation in `AuthHorizon`. | Unsolved 4-party protocol conflict (`PSD2 × FTC 435 × PayPal v2`). Direct technical fit with **Basin (`Tamarin` / `CCS 2025`)**, **Čapkun (post-auth payment fraud)**, and **Shinde (verified systems)** with zero LLM overlap vs. `paygate-bench`. | **SELECTED & LOCKED.** Strongest theoretical/formal rigor; Day 1 Docker/tap + Z3 backup eliminates toolchain stall risk. |
| **Option B (`PayAudit`)** | Static AST + `Z3` constraint + mock-PSP dynamic study of `25–35` open-source Financial MCP servers (`paypal/agent-toolkit`, `razorpay-mcp-server`) & GitHub checkout adapters. | Measures real external OSS bugs (`CVE-2026-68500`, `create_refund` full-capture default). | Rejected as primary because: (1) community MCP repos are heavily audited in 2026 (`Zhihao Li et al.` `10,240` servers), (2) auditing MCP toolkits blurs portfolio identity with `paygate-bench`, and (3) external multi-framework triage over `30` repos risks superficial findings inside `9` days. |
| **Option C (`ContractGap`)** | OpenAPI (`PayPal/Stripe/Adyen`) schema precondition blindness vs. **`Arazzo 1.1 + Z3`** stateful workflow contracts (`Respector` `ICSE '24` extension). | Real spec-to-mock bug (`remaining_amount` missing in PayPal response); uses brand-new `May 2026` Arazzo standard. | Preserved purely as supporting trace-grounding inside `AuthHorizon` (Option A uses [`evidence/paypal-sandbox-run.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/evidence/paypal-sandbox-run.json)'s real contract to anchor PSP visibility assumptions). |

---

## 4. LOCKED RESEARCH PROJECT: `Split-Link`

### Title
**`Split-Link`: Formal Verification and Implementation of Delegated Dynamic Linking for Deferred Split-Capture Commerce**

### Two-Sentence Plain-Language Formulation
> Online stores routinely place a single checkout hold on a buyer's card (`$90`) and later charge partial amounts, swap out-of-stock items, or extend expiring holds across weeks—operations where payment gateways like PayPal only check the total dollar cap and cannot verify what the buyer later agreed to. Using formal symbolic verification (`Tamarin` / `Z3`) and an executable PayPal-trace-grounded implementation, this research discovers four structural consent-bypass and equivocation attacks in standard deferred split-capture flows and constructs `Split-Link`, a lightweight cryptographic counter-receipt protocol proving line-item lineage, legal delay-consent boundaries (`<=30d` opt-out vs. `>30d`/secondary opt-in), and dispute non-equivocation even against a malicious merchant or unreliable network.

### Formal Threat Model (4 Parties + Dolev-Yao Network)
1. **Buyer (`B`, Trusted Human Intent + Signing Key `sk_B`):** Reviews checkout cart and post-checkout delay notices via WebAuthn/`Ed25519`-abstracted browser capability; keeps local copy of bilateral receipts (`STH_k`). Does **not** trust the merchant DB post-checkout.
2. **Merchant (`M`, Untrusted / Potentially Compromised Post-Checkout):** Runs checkout, stores SQLite state, receives supplier delay inputs (`untrusted parsing layer`), triggers partial captures, `/reauthorize`, or `SWAP` captures, and may attempt to alter prices/SKUs, skip mandatory opt-in, race concurrent authorizations, or truncate audit history before a chargeback dispute.
3. **Payment Service Provider (`PSP`, Honest-but-Semantic-Blind):** Enforces currency arithmetic (`total_captured <= cap`), `29d/3d` time rules, and idempotent `auth_id` settlement (abstracted faithfully from PayPal REST v2 + [`evidence/paypal-sandbox-run.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/evidence/paypal-sandbox-run.json)). Cannot natively read SKU names or FTC rules unless checked via `Split-Link`'s compact receipt verification policy.
4. **Dolev-Yao Network / Concurrent Adversary (`A`):** Intercepts, replays, reorders, drops, or races HTTP requests and async webhooks, attempts to reuse expired/other-order tokens, and injects concurrent capture calls. *(Note: Local AI notice parser sits strictly outside the Trusted Computing Base—even total compromise of `backend/ai/` reduces to a Dolev-Yao adversary message.)*

### Four Core Security Properties Verified Symbolically & Tested Concretely

| Property ID | Formal Security Property | Standard CaaS / Naive `AuthHorizon v0` Failure | `Split-Link` Cryptographic Mechanism |
| :--- | :--- | :--- | :--- |
| **`P1` (`Delegated Line-Item Dynamic Linking`)** | Any partial capture $c_j$ at time $t$ settles *either* an unopened shipped subset leaf from initial checkout Merkle Root $H_{\text{cart}} = \text{Merkle}([(sku_i, amt_i, qty_i)])$ *or* a buyer-signed Delta-Consent `sig_B(auth_id, epoch, SWAP, sku_old -> sku_new, delta_amt)` bounded by remaining unshipped cents. | PSP accepts any capture `<= $90` regardless of SKU swap/price manipulation; `v0` accepts unauthenticated `SWAP` (`E01`, `E02`, `E07`) and float rounding drift (`E09`). | Canonical minor-unit Merkle cart root locked at `authorize` + Buyer `Ed25519` counter-signatures bound to exact `swap_sku` & `cents` verified atomically via `AuthOracle`. |
| **`P2` (`Reauthorization Continuity`)** | Every capture executed under a refreshed `/reauthorize` handle (`auth_1`, `auth_2`, ...) must present an unbreakable hash chain link `h_r = H(auth_0 || ... || auth_{r-1} || auth_r || uncaptured_cents)` signed/referenced in subsequent consent proofs, and prior `auth_0` capabilities become void monotonically. | Naive flows detach `auth_1 != auth_0` (Allowing old approval replay across reauths or concurrent split races between `auth_0` and `auth_1`, or invalid post-void capture `E08`). | Monotonic epoch + `reauth_chain_hash` transition state enforced inside `BEGIN IMMEDIATE` split-phase DB lock + durable `GatewayIntent` recovery journal. |
| **`P3` (`Two-Tier FTC Consent Soundness`)** | Let `(round, delay_days, t_notice, t_dead)` characterize a delay transition: if `round == 1 && delay_days <= 30 && t_now >= t_dead`, implicit opt-out continuation is valid **iff** signed dispatch evidence `N_0` preceded promised fulfillment; if `round >= 2 || delay_days > 30 || indefinite`, *no* trace can reach capture without explicit `sig_B(OPT_IN, epoch)`. | Naive consent flags treat silence/timeouts blindly as approval (`Opt-Out Spoofing`) or accept late captures on stale delays without secondary opt-in. | Symbolic temporal predicates modeled cleanly in Tamarin/Z3 + enforced deterministically against injected `reference_date` clock (`backend/clock.py`). |
| **`P4` (`Bilateral Dispute Non-Equivocation`)** | Suppose `M` suppresses recent DB rows (`tail truncation`) or edits DB columns (`choice`, `amount`) before chargeback arbitration: an independent offline Arbitrator (`verify_dispute.py`) supplied with *only* `(pk_M, pk_B, MerchantExport)` and any Buyer-held checkpoint `STH_k` (`seq_k, hash_k, sig_M`) either validates full conservation or produces a cryptographic proof of merchant equivocation/omission. | Server-only SHA-256 (`v0`: `E03`, `E04`, `E05`) allows downgrade/column tampering; even server-only `Ed25519` hash chains fail silently under tail truncation (`Catena` witness problem). | Dual-signed chained consent log (`sig_B` inside merchant row + `sig_M` checkpoint receipt `STH_k` issued to buyer client), independently checkable offline without server trust. |

---

## 5. Falsifiable Hypotheses, Experiments & Failure Criteria

### Pre-Registered Hypotheses
1. **`H1` (`Formal Attack Discovery`):** Modeling standard PSP-blind split-capture (`auth -> partial_capture -> swap/delay -> /reauthorize`) in our symbolic verifier automatically produces **concrete counterexample attack traces** breaking `P1`, `P2`, `P3`, and `P4` (`0` manual attack encoding needed once baseline transition rules match REST semantics).
2. **`H2` (`Formal Safety Guarantee`):** Encoding `Split-Link`'s Merkle-cart commitment, monotonic `reauth_chain_hash`, FTC two-tier state rules, and bilateral `STH_k` checkpoints causes all symbolic lemmas for `P1–P4` to verify cleanly (`no attacks found` unbounded in Tamarin if bounded/inductive cleanly, and guaranteed exhaustively up to `K=3` splits/reauths in `Z3`).
3. **`H3` (`Systems Concurrency & Timeout Soundness`):** Under executable FastAPI+SQLite implementation (`AuthHorizon`), enforcing `Split-Link` over short `BEGIN IMMEDIATE` split-phase `GatewayIntent` journaling eliminates `10/10` frozen `v0` baseline exploits (`E01–E10` in [`results/baseline.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/baseline.json)), yields `0` ledger drift across ambiguous pre-commit/post-provider timeout crashes and `16`-thread `Barrier` races, **and exposes the exact latency cost of naive blocking locks** (`blocking IMMEDIATE` vs. split-phase intent reservations under `100–300ms` provider RTT).
4. **`H4` (`Executable Model-to-Code Equivalence`):** A stochastic `Hypothesis RuleBasedStateMachine` conformance runner (`300` episodes × `25` chaotic steps interleaving Dolev-Yao replays, crashes, webhook delays, reauths, and clock jumps) finds `0` state transitions in FastAPI/SQLite that violate the formal `Split-Link` state machine.

### Explicit Failure Criteria (Strict Honesty Rule)
* **Formal Verification Failure:** If `tamarin-prover` hits non-termination on cyclic reauthorization rules by Day 2 (`3 Dec`), **report honestly** which lemmas Tamarin proved directly vs. where loops forced restriction to **bounded `Z3` symbolic model checking** (`exact bound K stated openly` — never claim `"unbounded proof"` for bounded `Z3` checks!).
* **Trace/Implementation Failure:** If `AuthHorizon`'s executable `Hypothesis` conformance bridge uncovers even `1` state-transition mismatch between the formal model and FastAPI code, or if naive vs. split-phase concurrency shows `<10%` separation, document exact failing counterexamples cleanly in `results/` and fix or report openly.

---

## 6. Locked 9-Day Execution Schedule (`Wed 2 Dec – Thu 10 Dec 2026`)

| Date | Day | Deliverable & Verification Milestone | Output Files (`AuthHorizon/` only) |
| :--- | :---: | :--- | :--- |
| **2 Dec** | Day 1 | **Toolchain & Formal Threat Model:** Install `tamarin-prover` (`brew`/`docker`) + `z3-solver` inside `.venv`; verify toy Tamarin/Z3 sanity check passes. Finalize precise formal protocol specification (`4` roles, crypto terms, `P1–P4`). | `docs/PROTOCOL_SPEC.md`, `formal/` scaffolding |
| **3 Dec** | Day 2 | **Symbolic Formal Model — Naive Baseline (`Attacks Found`):** Encode standard CaaS deferred split-capture (`PayPal` semantics from `evidence/paypal-sandbox-run.json`) in Tamarin + Python/Z3 bounded model checker; save generated counterexample traces breaking `P1–P4`. | `formal/naive_split_capture.spthy` (or `.py` Z3), `results/formal_attacks_naive.json` |
| **4 Dec** | Day 3 | **Symbolic Formal Model — `Split-Link` Verified:** Encode `Split-Link` (`MerkleCart`, `reauth_chain_hash`, FTC round/time rules, dual receipts `STH_k`); prove `P1–P4` verified (`Tamarin` proofs + `Z3` bounded exhaustion check `K=3`). *(Day 3 Fallback Check: formal artifacts complete 100% by tonight!)* | `formal/split_link.spthy`, `formal/z3_bounded_verify.py`, `results/formal_verified_split_link.json` |
| **5 Dec** | Day 4 | **Core Crypto & Ledger Engine (`P1`, `P2`, `P4`):** Implement integer minor-unit `cents`, Merkle cart tree builder/verifier, `Ed25519` dual-signed buyer/merchant receipts (`STH_k` witness checkpoints), `reauth_chain_hash`, and trace-calibrated mock PayPal behavior (`no remaining_amount`, `SUM(captures)` check). | `backend/protocol/` (`merkle.py`, `receipts.py`, `state_machine.py`), unit tests |
| **6 Dec** | Day 5 | **Split-Phase Crash Recovery & FTC State Enforcement (`P3`):** Add `GatewayIntent` (`PENDING/UNKNOWN/SETTLED`) durable outbox, short `<2ms` `BEGIN IMMEDIATE` reservation lock, `/reauthorize` route + chain linkage, two-tier FTC clock engine (`backend/clock.py`), webhook dedup/ordering, & SPA path fix. | `backend/main.py`, `backend/reconciler.py`, `backend/database.py` |
| **7 Dec** | Day 6 | **Offline Arbitrator & Adversarial Concurrency Harness:** Build standalone zero-trust `scripts/verify_dispute.py` (`public keys + buyer receipt STH_k` catching middle tamper AND tail truncation!). Run `Barrier` (`2/4/8/16` threads) + `RTT` contention benchmark + crash-timeout matrix. | `scripts/verify_dispute.py`, `tests/protocol/test_concurrency_crashes.py`, `results/concurrency_crash_eval.json` |
| **8 Dec** | Day 7 | **Baseline Re-Attack + Model-to-Code `Hypothesis` Conformance (`H3–H4`):** Re-run [`scripts/run_baseline_exploits.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/scripts/run_baseline_exploits.py) (`v0-hackathon` `10/10` vs. `Split-Link` `0/10`). Run `Hypothesis` `300`-episode state-machine refinement test checking executable DB/HTTP transitions strictly match formal spec. | `tests/protocol/test_hypothesis_conformance.py`, `results/split_link_exploits.json`, `results/conformance_pbt.json` |
| **9 Dec** | Day 8 | **Reproducibility Audit & Documentation:** Re-verify every formal lemma, pytest suite, and JSON log cleanly from HEAD. Write complete paper-style `docs/REPORT.md` (with formal rules, attack trace diagrams, ablation metrics, & explicit scope/limitations) and update [`docs/WALKTHROUGH.md`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/docs/WALKTHROUGH.md) for ETH interviews. | `docs/REPORT.md`, `docs/WALKTHROUGH.md`, `README.md` |
| **10 Dec** | Day 9 | **Code & Artifact Freeze:** Verify zero diff on `evidence/paypal-sandbox-run.json`, zero untouched `paygate-bench` files, full clean `.venv/bin/pytest` + formal checks green, commit & tag `v1-split-link-freeze`. | Tag `v1-split-link-freeze` |
