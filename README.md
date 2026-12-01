# AuthHorizon

An applied security study on **split-capture payment authorization, client consent capability binding, and tamper-evident audit logging** in an asynchronous e-commerce checkout flow (`FastAPI` + `SQLite` + `React`, integrated with `PayPal REST v2`).

> **Current Status (Phase 0 — Baseline Established):**
> Tag [`v0-hackathon`](../../releases/tag/v0-hackathon) preserves the untouched initial prototype (`500afad`). An exploit suite verifying baseline protocol, authorization, reconciliation, and hash-chain flaws is stored under `tests/exploits/` with baseline outputs in `results/baseline.json` (generated during Phase 0). Hardening work proceeds incrementally through documented phases.

---

## Research Question

*How can a split-capture payment flow keep buyer consent, money, and audit records consistent when clients are malicious and the payment provider's API can fail mid-operation? Which attack classes break the unhardened baseline, and does the hardened design stop them?*

AuthHorizon is intentionally separated from AI prompt-injection benchmark studies (`paygate-bench`): its focus is **payment protocol integrity, object/function authorization, crash-safe idempotency, provider reconciliation, and cryptographic audit verification**.

---

## Quick Setup (Single-Process Local Runtime)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements.txt

# Run core backend test suite
.venv/bin/pytest -v
```

* Frontend TypeScript/React assets live under `frontend/`. Local `frontend/node_modules` and `frontend/dist` build artifacts are **not tested** when not built locally.
* Historical live PayPal Sandbox execution logs from `2026-11-10` are preserved unmodified in `evidence/paypal-sandbox-run.json`.

---

## Repository Status Matrix

| Area | Status | Notes |
|---|---|---|
| **Baseline Exploit Suite (`tests/exploits/`)** | Phase 0 | Executed against `v0-hackathon` worktree (`results/baseline.json`) |
| **Threat Model & Protocol Spec** | Pending (Phase 1) | `docs/THREAT_MODEL.md`, `docs/PROTOCOL_SPEC.md` |
| **Hardened Auth, Cents Ledger & Reconciler** | Pending (Phase 2) | Not yet implemented on `main` |
| **Ed25519 Audit Chain & Offline Verifier** | Pending (Phase 3) | Currently uses baseline `evidence.py` |
| **Stateful Fuzzing & Evaluation Report** | Pending (Phase 4) | Hypothesis installed; harness not yet implemented |

---

## License

MIT — see [LICENSE](LICENSE).
