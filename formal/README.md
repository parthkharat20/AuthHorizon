# Formal Verification Artifacts (`Split-Link`)

This directory contains the formal symbolic protocol models and bounded SMT equivalence checks for [`docs/PROTOCOL_SPEC.md`](../docs/PROTOCOL_SPEC.md):

1. `sanity_z3.py` — Z3 toolchain verification smoke test.
2. `naive_split_capture.spthy` / `z3_protocol_check.py` — Standard PSP-blind split-capture baseline demonstrating structural counterexamples against properties `P1–P4`. *(Day 2)*
3. `split_link.spthy` / `z3_protocol_check.py` — Hardened `Split-Link` protocol verifying `P1–P5`. *(Day 3)*
