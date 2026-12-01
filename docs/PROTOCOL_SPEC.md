# `Split-Link` Formal Protocol Specification (AuthHorizon v1)

**Status:** Formally Verified Specification (`CHECKPOINT 2 — Tamarin & Z3 Verified; pre-runtime implementation`)  
**Scope:** Multi-stage deferred payment authorization, split-shipment captures, reauthorization chains, and FTC 16 CFR Part 435 buyer consent binding.  
**Reference Empirical Anchor:** [`evidence/paypal-sandbox-run.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/evidence/paypal-sandbox-run.json) (`PayPal REST v2 Sandbox`).

---

## 1. Empirical Grounding: What the External Payment Provider Guarantees (and Omits)

From recorded PayPal REST v2 Sandbox traces in [`evidence/paypal-sandbox-run.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/evidence/paypal-sandbox-run.json):
* Creating and authorizing a split-shipment order yields an external `paypal_order_id` (e.g., `7U891083XF6499917`), an authorization handle `auth_0` (e.g., `2132789866529943B`), gross hold `amount` (`"90.00"` USD = `9000` cents), `status`, and `expiration_time` (`29` days after creation, e.g., `2026-11-10T08:24:56Z` $\to$ `2026-12-09T08:24:56Z`).
* `GET /v2/payments/authorizations/{id}` returns gross `amount` and `status` (`CREATED`, `PARTIALLY_CAPTURED`, `CAPTURED`, `VOIDED`), **not** `remaining_amount` and **not** individual SKU line items or buyer re-consent proofs.
* A sequence of partial captures (`POST /v2/payments/authorizations/{auth_id}/capture`) settles funds up to `total_cents`, after which a `3`-day honor expiry requires calling `/reauthorize`—generating a distinct authorization handle `auth_1 != auth_0`.

**Core Protocol Asymmetry:** Standard Payment Service Providers (`PSPs`) enforce only currency-sum conservation ($\sum c_j \le \text{total\_cents}$). The PSP cannot independently detect:
1. Whether captured funds settled shipped checkout items versus an unapproved substitution (`SWAP`),
2. Whether a capture under reauthorization handle `auth_1` properly descends from checkout authorization `auth_0`,
3. Whether delayed fulfillment complied with `FTC 16 CFR Part 435` (`<= 30d` opt-out vs. `> 30d` or secondary-round express opt-in), or
4. Whether a merchant tampered with or tail-truncated its consent database prior to chargeback representment.

---

## 2. Principals & Adversarial Threat Model

We model four principals plus an untrusted extraction boundary:

| Role | Symbol | Trust & Secret State | Adversarial Assumptions |
| :--- | :---: | :--- | :--- |
| **Buyer** | $B$ | Signing key $(sk_B, pk_B)$; local receipt store holding bilateral checkpoints $\text{STH}_k$. | Honest with respect to intent; untrusted network client inputs must still pass merchant/gateway bounds ($0 < \text{cents} \le \text{item\_cents}$). |
| **Merchant** | $M$ | Signing key $(sk_M, pk_M)$; local SQLite database & HTTP handlers. | **Potentially compromised / faulty post-checkout:** May race transactions, forge `WAIT`/`SWAP` consent, treat illegal `>30d` silence as opt-in, misuse `/reauthorize` handles, or tail-truncate SQLite audit rows before arbitration. |
| **Payment Provider** | $P$ | Authoritative hold ledger `cap_cents`, `captures[]`, `status`, `29d`/`3d` clock rules. | **Honest-but-Semantic-Blind:** Enforces currency sums and idempotency headers (`PayPal-Request-Id`); in `Split-Link`, settlement/arbitration additionally enforces cryptographic receipt lineage (`Verification Gate` / offline `Arbitrator`). |
| **Network Adversary** | $\mathcal{A}$ | Dolev-Yao control over HTTP channels and asynchronous webhook paths. | Intercepts, drops, delays, replays, reorders HTTP/webhook calls; launches parallel request bursts; injects mid-RPC timeouts after $P$ executes before $M$ commits. |
| **Untrusted AI Parser** | $\mathcal{U}$ | External supplier email text extraction (`backend/ai/`). | **Strictly outside the TCB:** Treated identically to untrusted adversary input; cannot mint signatures, touch prices, or invoke $P$. |

---

## 3. Canonical Data Types & Cryptographic Primitives

All hash functions $H(\cdot)$ denote SHA-256 with ASCII domain-separation prefixes; $\text{Sign}(sk, m)$ denotes deterministic **Ed25519** signatures over canonical JSON (`sort_keys=True`, compact separators, UTF-8). All monetary quantities are non-negative integers in minor units (`cents: int >= 0`); floating-point money representations are rejected at protocol entry.

### 3.1 Checkout Cart Merkle Commitment (`P1`)
Let order line items be indexed $i \in \{0, \dots, n-1\}$ with deterministic canonical leaves:
$$\text{Leaf}_i = \text{Canonical}(\{\texttt{idx}: i,\; \texttt{sku}: s_i,\; \texttt{unit\_cents}: u_i,\; \texttt{qty}: q_i,\; \texttt{line\_cents}: u_i \cdot q_i\})$$
$$L_i = H(\texttt{"SPLITLINK\_LEAF\_V1"} \parallel \text{Leaf}_i), \qquad H_{\text{cart}} = \text{MerkleRoot}([L_0, \dots, L_{n-1}])$$
Note: Internal binary nodes hash $H(\texttt{"SPLITLINK\_NODE\_V1"} \parallel left \parallel right)$ (with domain separation preventing second-preimage / leaf-vs-node confusion; odd nodes duplicate or promote deterministically with tree depth committed in `AuthCommit`).

At checkout authorization (`r = 0`), $B$ inspects the exact cart manifest and signs:
$$\text{AuthCommit} = \{\texttt{order\_ref},\; \texttt{auth\_0},\; H_{\text{cart}},\; \texttt{total\_cents},\; \texttt{promised\_ship\_ts},\; pk_B,\; pk_M\}$$
$$\sigma_{B,\text{init}} = \text{Sign}(sk_B,\; H(\texttt{"SPLITLINK\_INIT\_V1"} \parallel \text{Canonical}(\text{AuthCommit})))$$

**PKI Role-Domain Separation Invariant ($pk_B \neq pk_M$):** Buyer keys and merchant keys MUST belong to disjoint PKI role domains, and checkout authorization MUST reject any order where $pk_B = pk_M$. During Tamarin verification ([`formal/split_link.spthy`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/formal/split_link.spthy#L18-L35)), sharing a single key registry `!Ltk($Agent, ~sk)` allowed an adversary holding a leaked merchant key (`Reveal_Merchant_Key($M)`) to instantiate `$B = $M` and falsify `P1` and `P3` in `16` steps. Enforcing disjoint registration domains (`Register_Buyer_Key` / `Register_Merchant_Key` in Tamarin and $pk_B \neq pk_M$ validation at runtime) closes this key-confusion attack.

### 3.2 Reauthorization Lineage Chain (`P2`)
Let $r \ge 0$ index the authorization epoch:
$$h_0 = H(\texttt{"SPLITLINK\_REAUTH\_V1"} \parallel \texttt{GENESIS} \parallel \text{auth}_0 \parallel \texttt{total\_cents})$$
When $M$ invokes `/reauthorize` on $\text{auth}_{r-1}$, producing new PSP handle $\text{auth}_r$ over uncaptured remaining minor units $R_r = \text{total\_cents} - \sum c_j$:
$$h_r = H(\texttt{"SPLITLINK\_REAUTH\_V1"} \parallel h_{r-1} \parallel \text{auth}_{r-1} \parallel \text{auth}_r \parallel R_r)$$
Once $\text{auth}_r$ commits, $\text{auth}_{r-1}$ is monotonically retired: no further captures or new consents may reference $\text{auth}_{r-1}$.

### 3.3 Delay Dispatch & FTC 16 CFR Part 435 Rules (`P3`)
When item $i$ faces fulfillment delay in round $r \in \{1, 2, \dots\}$, $M$ emits signed Notice Commitment:
$$N_{i,r} = \{\texttt{order\_ref},\; \texttt{item\_idx}: i,\; \texttt{round}: r,\; \texttt{promised\_ts},\; \texttt{noticed\_ts},\; \texttt{delay\_days},\; \texttt{is\_definite},\; \texttt{deadline\_ts},\; \text{auth}_r,\; h_r\}$$
$$\sigma_{M,N} = \text{Sign}(sk_M,\; H(\texttt{"SPLITLINK\_NOTICE\_V1"} \parallel \text{Canonical}(N_{i,r})))$$

Notice validity requires item $i$ not to be in any terminal/settled state ($\texttt{status}_i \notin \{\texttt{SHIPPED}, \texttt{CANCELLED}\}$, nor order in $\{\texttt{COMPLETED}, \texttt{VOIDED}\}$), $\texttt{noticed\_ts} \le \texttt{promised\_ts}$, and $\texttt{deadline\_ts} > \texttt{noticed\_ts}$. *(In bounded `Z3` checking, omitting this non-settled guard permitted post-capture notices/reauthorizations to desynchronize round metadata and falsify `P1–P3`.)* Two mutually exclusive legal regimes govern item $i$:
* **Tier 1 (`OPT_OUT_ELIGIBLE`):** $\texttt{round} = 1 \;\land\; \texttt{is\_definite} = \texttt{True} \;\land\; 1 \le \texttt{delay\_days} \le 30$. Permits buyer response $\in \{\texttt{WAIT}, \texttt{SWAP}, \texttt{CANCEL}\}$, **or** automatic opt-out continuation (`OPT_OUT_EXPIRED`) only when server clock $t_{\text{now}} \ge \texttt{deadline\_ts}$ and no `CANCEL` was recorded.
* **Tier 2 (`OPT_IN_MANDATORY`):** $\texttt{round} \ge 2 \;\lor\; \texttt{is\_definite} = \texttt{False} \;\lor\; \texttt{delay\_days} > 30$. Silence/expiration **must never** authorize hold continuation or capture; reaching $t_{\text{now}} \ge \texttt{deadline\_ts}$ without explicit buyer signature forces automatic unshipped cancellation (`AUTO_VOID_UNSHIPPED`).

### 3.4 Consent Log Entry & Bilateral Witness Checkpoints (`P4`)
Each consent event $k \ge 1$ binds *every* materialized ledger field cleanly inside one canonical payload:
$$\text{ConsentPayload}_k = \{\texttt{seq}: k,\; \texttt{prev\_hash}: c_{k-1},\; \texttt{order\_ref},\; \texttt{item\_idx},\; \texttt{round}: r,\; \texttt{auth\_id}: \text{auth}_r,\; \texttt{reauth\_hash}: h_r,\; \texttt{notice\_hash}: H(N_{i,r}),\; \texttt{choice},\; \texttt{swapped\_sku},\; \texttt{swapped\_cents},\; \texttt{displayed\_text},\; \texttt{locale},\; \texttt{ts\_utc}\}$$
where $c_0 = \texttt{"0"}^{64}$ (`GENESIS_HASH`).
* For active choices $\texttt{choice} \in \{\texttt{WAIT}, \texttt{SWAP}, \texttt{CANCEL}\}$: requires fresh buyer signature $\sigma_{B,k} = \text{Sign}(sk_B,\; H(\texttt{"SPLITLINK\_CONSENT\_V1"} \parallel \text{Canonical}(\text{ConsentPayload}_k)))$ and valid one-time capability nonce bound to $(\texttt{order\_ref}, \texttt{item\_idx}, \texttt{round})$.
* For $\texttt{SWAP}$: $\texttt{swapped\_sku}$ must resolve strictly against merchant's server-authoritative catalog (`never raw caller price`) with $0 < \texttt{swapped\_cents} \le \text{item\_unshipped\_cents}$.
* Merchant links chain digest and counter-signs checkpoint receipt $\text{STH}_k$:
  $$c_k = H(\texttt{"SPLITLINK\_CHAIN\_V1"} \parallel c_{k-1} \parallel \text{Canonical}(\text{ConsentPayload}_k) \parallel \sigma_{B,k})$$
  $$\text{STH}_k = \{\texttt{order\_ref},\; \texttt{seq}: k,\; \texttt{chain\_head}: c_k,\; \texttt{captured\_cents}: C_k,\; \texttt{reauth\_hash}: h_r,\; \texttt{ts\_utc}\}, \qquad \sigma_{M,k} = \text{Sign}(sk_M, \text{STH}_k)$$
  Returned to $B$ as a **Buyer Witness Checkpoint**, enabling $B$ to prove tail truncation if $M$ drops row(s) $\le k$ before dispute arbitration.

---

## 4. State Machine & Crash-Safe Execution Invariants

### 4.1 Order & Line-Item Finite State Machines
* **Order Status:**
  * `CREATED` $\to$ `AUTHORIZED` | `VOIDED`
  * `AUTHORIZED` $\to$ `PARTIALLY_CAPTURED` | `COMPLETED` | `VOIDED`
  * `PARTIALLY_CAPTURED` $\to$ `COMPLETED` | `VOIDED` *(remaining uncaptured portion voided)*
  * Terminal states `{COMPLETED, VOIDED}` admit **zero** further authorizations, consents, or captures.
* **Monetary Conservation Invariant:** At every observable database commit boundary:
  $$\texttt{captured\_cents} + \texttt{held\_cents} + \texttt{voided\_cents} = \texttt{total\_cents}, \qquad \texttt{captured\_cents} = \sum_{a \in \text{settled\_captures}} a.\texttt{amount\_cents}$$
  with no `float` arithmetic and zero reliance on missing PSP fields like `remaining_amount`.

### 4.2 Split-Phase Intent Journal (`GatewayIntent`)
To tolerate crashes and ambiguous timeouts during $M \leftrightarrow P$ HTTP RPCs without holding long SQLite write locks:
1. **Phase A (Short `BEGIN IMMEDIATE` < 2 ms):** Validate state FSM + capability single-use + consent signature + catalog/balance bounds $\to$ mark capability consumed & insert durable `GatewayIntent(intent_id, action, amount_cents, payload_sha256, idempotency_key=UUID5(order_ref, intent_id), state='PENDING')` $\to$ commit & release DB lock.
2. **Phase B (No DB Write Lock Held):** Execute PSP HTTP call with deterministic `PayPal-Request-Id = idempotency_key`. On timeout/network error, record intent state `UNKNOWN` and fail-closed (`no optimistic SHIPPED/COMPLETED update`).
3. **Phase C (Short `BEGIN IMMEDIATE` Recovery / Settle):** Reconcile via authoritative `GET /v2/payments/captures/{id}` and live `SUM(captures)` (`GET /v2/payments/authorizations/{id}`); transition `UNKNOWN` $\to$ `SETTLED` (creating `CaptureAudit`) or cleanly abort only if PSP confirms non-execution. Reused idempotency keys with distinct `payload_sha256` reject with deterministic mismatch error.

---

## 5. Formal Security Properties for Symbolic Verification (`P1`–`P5`)

These exact properties define the formal lemmas checked in **`formal/`** (Tamarin `.spthy` primary + Z3 bounded SMT exhaustiveness verifier):

1. **`P1` (`Injective Item-Lineage & No Unconsented Swap`):** For every settlement trace finalizing amount $a$ on item $i$ under $(\text{order\_ref}, \text{auth}_r)$, either $a$ equals leaf $(s_i, u_i \cdot q_i)$ in $H_{\text{cart}}$ verified via $\sigma_{B,\text{init}}$ (non-delayed shipment), *or* there exists an injective prior buyer consent $\sigma_{B,k}$ over exact $(\text{SWAP}, s'_i, a)$ with $a \le \text{line\_cents}_i$ matching $h_r$.
2. **`P2` (`Reauthorization Continuity & Non-Replay`):** No adversary or compromised merchant can use consent signed under epoch/handle $\text{auth}_{r-1}$ or another order $\text{order}'$ to settle under $\text{auth}_r$ without the unbroken commitment chain $h_r$; retired handles accept zero captures.
3. **`P3` (`FTC Tier-2 Mandatory Opt-In Soundness`):** In every valid trace where $\texttt{round} \ge 2 \lor \neg \texttt{is\_definite} \lor \texttt{delay\_days} > 30$, if item $i$ reaches capture or continued hold past deadline, a matching explicit buyer $\sigma_{B,k}$ for `WAIT`/`SWAP` occurred prior to settlement (`implicit OPT_OUT_EXPIRED is unsatisfiable in Tier 2`).
4. **`P4` (`Bilateral Non-Equivocation / Truncation Detection`):** Given any merchant dispute bundle $\mathcal{E}$ verified by offline arbitrator `verify_dispute(pk_M, pk_B, \mathcal{E}, \text{STH}_k)` holding honest buyer checkpoint $\text{STH}_k$, if $M$ modifies any column in entries $1 \dots k$ **or** omits/truncates any prefix/suffix entry $\le k$, arbitration deterministically rejects (`EQUIVOCATION_OR_TRUNCATION_PROVEN`) rather than returning `VALID`.
5. **`P5` (`Split-Phase Ledger Conservation`):** Across any concurrent interleaving of capture/consent/reauth threads and RPC timeouts up to bounded depth $K$, total captured cents per order never exceeds `total_cents` and every item status strictly aligns with settled PSP captures.

---

## 6. Protocol Baseline vs. `Split-Link` Evaluation Mapping

| Layer | Baseline Subject | `Split-Link` Treatment |
| :--- | :--- | :--- |
| **Symbolic Protocol (`formal/`, verified in `results/formal_verification.json`)** | Standard CaaS split-capture (currency cap only at $P$, no Merkle cart, unlinked `/reauthorize`, boolean opt-out, server-only log). | Tamarin `1.12.0`: `naive_split_capture.spthy` verifies reachability (`8` steps, `1.16s`) and falsifies `P1–P4` (`7, 16, 5, 6` steps); `split_link.spthy` verifies `3` honest traces (`25, 9, 13` steps) + `4` safety lemmas (`111, 11, 77, 12` steps, `16.85s`). Z3 `STEPS=6`: `5/5 sat` (`15.98–45.43 ms`) vs. `5/5 unsat` (`23.45–25.63 ms`). |
| **Executable Code** | Frozen tag `v0-hackathon` (`10/10` exploited in [`results/baseline.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/baseline.json)). | FastAPI + SQLite `Split-Link` implementation achieving `0/10` on baseline exploits + zero violations across `Hypothesis` model-to-code conformance (`300` episodes × `25` steps) + `Barrier` concurrency (`2/4/8/16` workers). *(Pending Day 4+)* |
