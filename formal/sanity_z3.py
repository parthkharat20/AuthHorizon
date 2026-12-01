"""Sanity check confirming Z3 SMT solver is operational inside .venv."""

import z3


def verify_conservation_sanity() -> bool:
    auth_cents = z3.Int("auth_cents")
    cap_a = z3.Int("cap_a")
    cap_b = z3.Int("cap_b")

    solver = z3.Solver()
    solver.add(auth_cents == 9000)
    solver.add(cap_a >= 0, cap_b >= 0)
    solver.add(cap_a + cap_b <= auth_cents)
    # Negation of conservation: can total exceed 9000? Must be unsat.
    solver.add(cap_a + cap_b > 9000)
    return solver.check() == z3.unsat


if __name__ == "__main__":
    assert verify_conservation_sanity()
    print("Z3 sanity check PASSED (conservation negation unsat).")
