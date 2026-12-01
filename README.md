# AuthHorizon (`Split-Link`)

Formal symbolic verification (**Tamarin Prover** + **Z3**) and executable conformance runtime (`FastAPI` + `SQLite WAL`) for **Delegated Dynamic Linking in Deferred Split-Capture Payments** (`PayPal REST v2`, `PSD2 RTS Art. 5`, `FTC 16 CFR Part 435`).

> **Code & Artifact Freeze (`v1-split-link-freeze`):**
> * Frozen initial baseline prototype: tag [`v0-hackathon`](../../releases/tag/v0-hackathon) (`500afad`, `10/10 EXPLOITED` in [`results/baseline.json`](results/baseline.json)).
> * Preserved live PayPal REST v2 Sandbox trace (`2026-11-10`): [`evidence/paypal-sandbox-run.json`](evidence/paypal-sandbox-run.json) *(unmodified)*.
> * Technical report & proof walkthrough: [`docs/REPORT.md`](docs/REPORT.md), [`docs/PROTOCOL_SPEC.md`](docs/PROTOCOL_SPEC.md), and [`docs/WALKTHROUGH.md`](docs/WALKTHROUGH.md).

---

## Core Research Question

*How can a deferred split-capture payment workflow preserve line-item authorization lineage, buyer delay-consent legality (`<=30d` opt-out vs. `>30d`/secondary-round mandatory opt-in), monetary conservation, and dispute non-equivocation when clients or merchants may act maliciously post-checkout and external provider RPCs can fail mid-operation?*

AuthHorizon (`Split-Link`) is intentionally separate from AI agent prompt-injection benchmarks (`paygate-bench`); its scope covers **security protocol verification, integer minor-unit ledger accounting, crash-safe concurrency locking, and bilateral cryptographic non-equivocation**.

---

## Repository Status & Verified Results

| Artifact / Suite | Location | Verified Outcome |
| :--- | :--- | :--- |
| **Formal Symbolic Proofs (`Tamarin 1.12.0` + `Z3 5.4.1`)** | [`formal/`](formal/), [`results/formal_verification.json`](results/formal_verification.json) | `naive_split_capture.spthy` falsifies `P1–P4` (`7, 16, 5, 6` steps); `split_link.spthy` verifies `3/3` honest traces + `4/4` unbounded safety lemmas (`111, 11, 77, 12` steps, `16.85s`). Z3 `STEPS=6`: `Baseline-CaaS` `5/5 sat` vs. `Split-Link` `5/5 unsat`. |
| **Baseline Exploit Defense (`E01–E10`)** | [`tests/exploits/`](tests/exploits/), [`results/split_link_exploits.json`](results/split_link_exploits.json) | `v0-hackathon`: `10/10 EXPLOITED` ([`results/baseline.json`](results/baseline.json)) $\to$ `Split-Link`: **`10/10 BLOCKED` (`0/10 EXPLOITED`)**. |
| **Concurrency Races, Lock Ablation & Fault Matrix** | [`scripts/run_concurrency_eval.py`](scripts/run_concurrency_eval.py), [`results/concurrency_crash_eval.json`](results/concurrency_crash_eval.json) | `8/8` `Barrier(2/4/8/16)` race tests yield single winner (`0` conservation errors); `split_phase` vs. `coarse_blocking` reaches **`8.34x` speedup** (`N=16, RTT=200ms`, `1.70 ms` vs. `206.22 ms` lock hold); `6/6` timeout/ghost-capture faults fail closed. |
| **Model-to-Code `Hypothesis` Conformance** | [`tests/protocol/test_hypothesis_conformance.py`](tests/protocol/test_hypothesis_conformance.py), [`results/conformance_pbt.json`](results/conformance_pbt.json) | **`309` episodes** (`6,580` transitions, `686` rejected attacks, `2,936` continuous offline arbitrations) in `51.08s`: **`0` violations**. |
| **Offline Zero-Trust Dispute Arbitrator CLI** | [`scripts/verify_dispute.py`](scripts/verify_dispute.py) | Verifies Merkle cart commitments, conservation, `/reauthorize` chains, FTC rules, Ed25519 chains, & buyer `STH_k` checkpoints offline without server/DB access. |
| **Automated Pytest Suite** | `.venv/bin/pytest -q` | **`104 passed`** across unit, formal well-formedness/Z3, CLI, concurrency/crash, runtime, and API suites. |

---

## Key Architecture Layout

* [`formal/`](formal/) — Tamarin theories (`naive_split_capture.spthy`, `split_link.spthy`, `sanity_tamarin.spthy`) and bounded `Z3` SMT verifier (`z3_protocol_check.py`).
* [`backend/protocol/`](backend/protocol/) — Minor-unit integer `money.py`, Cart Merkle trees `merkle.py`, domain-separated Ed25519 receipts & `STH_k` checkpoints `receipts.py`, FTC/FSM guards `state_machine.py`, and offline `arbitrator.py`.
* [`backend/gateway/`](backend/gateway/) — Trace-calibrated `mock_gateway.py` (omitting synthetic `remaining_amount`, supporting `/reauthorize` handle rotation) and `SplitPhaseCoordinator` (`intent_runner.py`).
* [`scripts/`](scripts/) — Reproducibility scripts: `run_formal_checks.py`, `run_baseline_exploits.py`, `run_concurrency_eval.py`, `run_conformance_pbt.py`, `verify_dispute.py`.
* [`docs/`](docs/) — Technical research report [`REPORT.md`](docs/REPORT.md), formal specification [`PROTOCOL_SPEC.md`](docs/PROTOCOL_SPEC.md), and module walkthrough [`WALKTHROUGH.md`](docs/WALKTHROUGH.md).

---

## Reproducing All Results Locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements.txt

# 1. Full test suite (unit + formal Z3/Tamarin checks + concurrency + protocol runtime)
.venv/bin/pytest -q

# 2. Full Tamarin + Z3 formal verification (requires tamarin-prover + maude)
.venv/bin/python scripts/run_formal_checks.py --output results/formal_verification.json

# 3. Baseline E01-E10 exploit matrix vs. HEAD
.venv/bin/python scripts/run_baseline_exploits.py --ref HEAD --output results/split_link_exploits.json

# 4. Barrier(2/4/8/16) races, RTT lock ablation, & crash-recovery benchmark
.venv/bin/python scripts/run_concurrency_eval.py --output results/concurrency_crash_eval.json

# 5. Full 300-episode x 25-step Hypothesis model-to-code conformance
.venv/bin/python scripts/run_conformance_pbt.py --episodes 300 --steps 25 --output results/conformance_pbt.json
```

* Frontend React UI sources under [`frontend/`](frontend/) are not tested against the authenticated `/consent-challenge` Ed25519 signature endpoints when not built locally.

---

## License

MIT — see [LICENSE](LICENSE).
