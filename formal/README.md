# Formal Verification Artifacts (`Split-Link`)

This directory contains the symbolic Dolev-Yao models (Tamarin Prover) and bounded SMT transition checks (`Z3`) backing [`docs/PROTOCOL_SPEC.md`](../docs/PROTOCOL_SPEC.md):

1. [`sanity_tamarin.spthy`](sanity_tamarin.spthy) & [`sanity_z3.py`](sanity_z3.py) — Toolchain smoke tests verifying signature unforgeability and minor-unit conservation inside this environment.
2. [`naive_split_capture.spthy`](naive_split_capture.spthy) — Standard PSP-blind split-capture baseline demonstrating concrete Dolev-Yao attack traces falsifying `P1–P4` (`P1`: 7 steps, `P2`: 16 steps, `P3`: 5 steps, `P4`: 6 steps).
3. [`split_link.spthy`](split_link.spthy) — Hardened `Split-Link` protocol verifying 3 honest execution traces (`exists-trace`) and all 4 unbounded safety/non-equivocation lemmas (`P1–P4`, `all-traces`) under post-checkout merchant key compromise (`Reveal_Merchant_Key`) and Dolev-Yao network control.
4. [`z3_protocol_check.py`](z3_protocol_check.py) — Bounded (`STEPS=6`) SMT encoding comparing `Baseline-CaaS` (`5/5 sat` counterexamples) against `Split-Link` (`5/5 unsat`) across `P1–P5`.

## Reproducing Archived Verification Logs

```bash
.venv/bin/python scripts/run_formal_checks.py --output results/formal_verification.json
.venv/bin/pytest tests/formal/ -q
```
