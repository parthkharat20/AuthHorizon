"""Bounded Z3 symbolic model checker for naive CaaS vs Split-Link (P1-P5).

Models symbolic multi-step state transitions over horizon t = 0..STEPS-1
for an order of 3 line items ($30 + $30 + $30 = 9000 cents). All numbers
are symbolic Z3 Int/Bool constraints; no concrete hardcoded attack inputs.
"""

from dataclasses import dataclass
from typing import Dict, Any, List
import json
import os
import time
import z3

STEPS = 6

# Action enums
ACT_IDLE = 0
ACT_SHIP_STOCK = 1
ACT_NOTICE = 2
ACT_REAUTH = 3
ACT_CONSENT = 4
ACT_CAPTURE_CONSENTED = 5
ACT_TIMEOUT_OPT_OUT = 6
ACT_VOID = 7

# Choice enums
CH_NONE = 0
CH_WAIT = 1
CH_SWAP = 2
CH_CANCEL = 3

CAP_CENTS = 9000
ITEM2_CENTS = 3000
PROMISED_TS = 10


@dataclass
class TraceVars:
    action: List[z3.ArithRef]
    item_idx: List[z3.ArithRef]
    amt: List[z3.ArithRef]
    active_auth: List[z3.ArithRef]
    reauth_hash_ok: List[z3.BoolRef]
    auth_retired: List[List[z3.BoolRef]]  # [t][epoch 0..2]
    captured: List[z3.ArithRef]
    voided: List[z3.BoolRef]
    delay_round: List[z3.ArithRef]
    delay_days: List[z3.ArithRef]
    is_definite: List[z3.BoolRef]
    consent_choice: List[z3.ArithRef]
    consent_signed: List[z3.BoolRef]
    consent_auth: List[z3.ArithRef]
    consent_cents: List[z3.ArithRef]
    consent_is_swap: List[z3.BoolRef]
    merkle_leaf_match: List[z3.BoolRef]
    clock_ts: List[z3.ArithRef]
    deadline_ts: List[z3.ArithRef]
    # Audit log length at merchant vs buyer STH checkpoint
    log_len: List[z3.ArithRef]
    buyer_sth_seq: List[z3.ArithRef]
    dispute_tamper_drop: z3.ArithRef
    arbitrator_accepts: z3.BoolRef
    # Final item-2 settlement witness tracking
    item2_settled: List[z3.BoolRef]
    item2_settled_amt: List[z3.ArithRef]
    item2_settled_via_opt_out: List[z3.BoolRef]
    item2_settled_with_sig: List[z3.BoolRef]
    item2_settled_is_swap: List[z3.BoolRef]
    item2_settled_auth_epoch: List[z3.ArithRef]
    item2_settled_reauth_ok: List[z3.BoolRef]
    item2_settled_round: List[z3.ArithRef]
    item2_settled_days: List[z3.ArithRef]
    item2_settled_definite: List[z3.BoolRef]
    item2_settled_consent_auth: List[z3.ArithRef]


def build_trace(solver: z3.Solver, split_link: bool) -> TraceVars:
    """Encode common world semantics + baseline vs Split-Link enforcement."""
    v = TraceVars(
        action=[z3.Int(f"act_{t}") for t in range(STEPS)],
        item_idx=[z3.Int(f"item_{t}") for t in range(STEPS)],
        amt=[z3.Int(f"amt_{t}") for t in range(STEPS)],
        active_auth=[z3.Int(f"auth_{t}") for t in range(STEPS + 1)],
        reauth_hash_ok=[z3.Bool(f"rhash_{t}") for t in range(STEPS + 1)],
        auth_retired=[[z3.Bool(f"ret_{t}_{e}") for e in range(3)] for t in range(STEPS + 1)],
        captured=[z3.Int(f"cap_{t}") for t in range(STEPS + 1)],
        voided=[z3.Bool(f"void_{t}") for t in range(STEPS + 1)],
        delay_round=[z3.Int(f"dround_{t}") for t in range(STEPS + 1)],
        delay_days=[z3.Int(f"ddays_{t}") for t in range(STEPS + 1)],
        is_definite=[z3.Bool(f"def_{t}") for t in range(STEPS + 1)],
        consent_choice=[z3.Int(f"ch_{t}") for t in range(STEPS + 1)],
        consent_signed=[z3.Bool(f"sig_{t}") for t in range(STEPS + 1)],
        consent_auth=[z3.Int(f"cauth_{t}") for t in range(STEPS + 1)],
        consent_cents=[z3.Int(f"ccents_{t}") for t in range(STEPS + 1)],
        consent_is_swap=[z3.Bool(f"cswap_{t}") for t in range(STEPS + 1)],
        merkle_leaf_match=[z3.Bool(f"mleaf_{t}") for t in range(STEPS)],
        clock_ts=[z3.Int(f"clk_{t}") for t in range(STEPS + 1)],
        deadline_ts=[z3.Int(f"dead_{t}") for t in range(STEPS + 1)],
        log_len=[z3.Int(f"loglen_{t}") for t in range(STEPS + 1)],
        buyer_sth_seq=[z3.Int(f"bsth_{t}") for t in range(STEPS + 1)],
        dispute_tamper_drop=z3.Int("tamper_drop"),
        arbitrator_accepts=z3.Bool("arb_ok"),
        item2_settled=[z3.Bool(f"i2set_{t}") for t in range(STEPS + 1)],
        item2_settled_amt=[z3.Int(f"i2amt_{t}") for t in range(STEPS + 1)],
        item2_settled_via_opt_out=[z3.Bool(f"i2opt_{t}") for t in range(STEPS + 1)],
        item2_settled_with_sig=[z3.Bool(f"i2sig_{t}") for t in range(STEPS + 1)],
        item2_settled_is_swap=[z3.Bool(f"i2swp_{t}") for t in range(STEPS + 1)],
        item2_settled_auth_epoch=[z3.Int(f"i2authe_{t}") for t in range(STEPS + 1)],
        item2_settled_reauth_ok=[z3.Bool(f"i2rhok_{t}") for t in range(STEPS + 1)],
        item2_settled_round=[z3.Int(f"i2rnd_{t}") for t in range(STEPS + 1)],
        item2_settled_days=[z3.Int(f"i2days_{t}") for t in range(STEPS + 1)],
        item2_settled_definite=[z3.Bool(f"i2def_{t}") for t in range(STEPS + 1)],
        item2_settled_consent_auth=[z3.Int(f"i2cauth_{t}") for t in range(STEPS + 1)],
    )

    # Initial state at t = 0
    solver.add(
        v.active_auth[0] == 0,
        v.reauth_hash_ok[0] == True,
        v.auth_retired[0][0] == False,
        v.auth_retired[0][1] == False,
        v.auth_retired[0][2] == False,
        v.captured[0] == 0,
        v.voided[0] == False,
        v.delay_round[0] == 0,
        v.delay_days[0] == 0,
        v.is_definite[0] == True,
        v.consent_choice[0] == CH_NONE,
        v.consent_signed[0] == False,
        v.consent_auth[0] == 0,
        v.consent_cents[0] == 0,
        v.consent_is_swap[0] == False,
        v.clock_ts[0] == 1,
        v.deadline_ts[0] == 15,
        v.log_len[0] == 0,
        v.buyer_sth_seq[0] == 0,
        v.item2_settled[0] == False,
        v.item2_settled_amt[0] == 0,
        v.item2_settled_via_opt_out[0] == False,
        v.item2_settled_with_sig[0] == False,
        v.item2_settled_is_swap[0] == False,
        v.item2_settled_auth_epoch[0] == 0,
        v.item2_settled_reauth_ok[0] == True,
        v.item2_settled_round[0] == 0,
        v.item2_settled_days[0] == 0,
        v.item2_settled_definite[0] == True,
        v.item2_settled_consent_auth[0] == 0,
    )

    for t in range(STEPS):
        a = v.action[t]
        solver.add(a >= ACT_IDLE, a <= ACT_VOID)
        solver.add(v.item_idx[t] >= 0, v.item_idx[t] <= 2)
        solver.add(v.amt[t] >= 0, v.amt[t] <= CAP_CENTS)
        solver.add(v.clock_ts[t + 1] >= v.clock_ts[t], v.clock_ts[t + 1] <= 100)

        # Invariant domain bounds on symbolic epoch & log lengths
        used_auth = z3.Int(f"used_auth_{t}")
        solver.add(used_auth >= 0, used_auth <= 2)

        # Ship non-delayed item via leaf commitment
        ship_cond = a == ACT_SHIP_STOCK
        # Delay notice dispatch
        notice_cond = a == ACT_NOTICE
        reauth_cond = a == ACT_REAUTH
        consent_cond = a == ACT_CONSENT
        cap_consent_cond = a == ACT_CAPTURE_CONSENTED
        opt_out_cond = a == ACT_TIMEOUT_OPT_OUT
        void_cond = a == ACT_VOID
        idle_cond = a == ACT_IDLE

        # Symbolic parameters for notice/consent/reauth transitions
        new_d_days = z3.Int(f"new_ddays_{t}")
        new_is_def = z3.Bool(f"new_isdef_{t}")
        new_choice = z3.Int(f"new_ch_{t}")
        new_sig = z3.Bool(f"new_sig_{t}")
        new_swap_cents = z3.Int(f"new_swp_c_{t}")
        new_auth = z3.Int(f"new_auth_{t}")
        solver.add(new_d_days >= 1, new_d_days <= 60)
        solver.add(new_choice >= CH_WAIT, new_choice <= CH_CANCEL)
        solver.add(new_swap_cents >= 0, new_swap_cents <= CAP_CENTS)
        solver.add(new_auth >= 0, new_auth <= 2)

        # Re-used or retired auth check
        if split_link:
            # Split-Link guards enforced before transitions succeed
            solver.add(z3.Implies(a != ACT_IDLE, z3.Not(v.voided[t])))
            # P1: Ship-stock only settles exact Merkle leaf amt (3000) for non-delayed, non-settled items
            solver.add(z3.Implies(
                ship_cond,
                z3.And(
                    v.merkle_leaf_match[t],
                    v.amt[t] == 3000,
                    v.captured[t] + v.amt[t] <= CAP_CENTS,
                    z3.Implies(v.item_idx[t] == 2, z3.And(v.delay_round[t] == 0, z3.Not(v.item2_settled[t]))),
                    used_auth == v.active_auth[t],
                    z3.Not(z3.Or(
                        z3.And(used_auth == 0, v.auth_retired[t][0]),
                        z3.And(used_auth == 1, v.auth_retired[t][1]),
                        z3.And(used_auth == 2, v.auth_retired[t][2]),
                    )),
                ),
            ))
            # Terminal-item guard: cannot emit delay notice or buyer consent once item 2 is settled
            solver.add(z3.Implies(notice_cond, z3.And(v.item_idx[t] == 2, z3.Not(v.item2_settled[t]))))
            # P2: Reauthorize must advance epoch monotonically and mark prior handle retired + maintain chain hash
            solver.add(z3.Implies(
                reauth_cond,
                z3.And(
                    v.active_auth[t] < 2,
                    new_auth == v.active_auth[t] + 1,
                    v.reauth_hash_ok[t],
                ),
            ))
            # Consent guard: authentic buyer signature bound to current auth_epoch and catalog ceiling
            solver.add(z3.Implies(
                consent_cond,
                z3.And(
                    new_sig == True,  # valid Ed25519 buyer sig verified
                    v.delay_round[t] >= 1,
                    z3.Not(v.item2_settled[t]),
                    z3.Implies(new_choice == CH_SWAP, z3.And(new_swap_cents > 0, new_swap_cents <= ITEM2_CENTS)),
                    z3.Implies(new_choice != CH_SWAP, new_swap_cents == 0),
                ),
            ))
            # P1/P2/P3 for consented capture on item 2
            solver.add(z3.Implies(
                cap_consent_cond,
                z3.And(
                    v.item_idx[t] == 2,
                    v.consent_signed[t],
                    z3.Or(v.consent_choice[t] == CH_WAIT, v.consent_choice[t] == CH_SWAP),
                    v.consent_auth[t] == v.active_auth[t],
                    used_auth == v.active_auth[t],
                    v.reauth_hash_ok[t],
                    z3.Implies(v.consent_choice[t] == CH_SWAP, v.amt[t] == v.consent_cents[t]),
                    z3.Implies(v.consent_choice[t] == CH_WAIT, v.amt[t] == ITEM2_CENTS),
                    v.captured[t] + v.amt[t] <= CAP_CENTS,
                    z3.Not(v.item2_settled[t]),
                ),
            ))
            # P3: Opt-out continuation allowed STRICTLY iff Tier 1 (round == 1, definite, delay_days <= 30, clock >= deadline)
            solver.add(z3.Implies(
                opt_out_cond,
                z3.And(
                    v.item_idx[t] == 2,
                    v.delay_round[t] == 1,
                    v.is_definite[t] == True,
                    v.delay_days[t] <= 30,
                    v.clock_ts[t] >= v.deadline_ts[t],
                    v.consent_choice[t] != CH_CANCEL,
                    used_auth == v.active_auth[t],
                    v.reauth_hash_ok[t],
                    v.amt[t] == ITEM2_CENTS,
                    v.captured[t] + v.amt[t] <= CAP_CENTS,
                    z3.Not(v.item2_settled[t]),
                ),
            ))
        else:
            # Baseline CaaS (PayPal/PSP-blind merchant): PSP only checks cumulative <= CAP_CENTS (or baseline allows sloppy consent/reauth/float-free cap checks)
            # Notice baseline even assumes PSP enforces captured + amt <= CAP_CENTS, showing protocol flaws still break P1-P4!
            solver.add(z3.Implies(
                z3.Or(ship_cond, cap_consent_cond, opt_out_cond),
                v.captured[t] + v.amt[t] <= CAP_CENTS,
            ))
            solver.add(z3.Implies(cap_consent_cond, v.item_idx[t] == 2))
            solver.add(z3.Implies(opt_out_cond, z3.And(v.item_idx[t] == 2, v.delay_round[t] >= 1)))
            solver.add(z3.Implies(reauth_cond, new_auth > v.active_auth[t]))

        # State evolution t -> t+1
        # Active auth & retirement & reauth_hash_ok
        solver.add(v.active_auth[t + 1] == z3.If(reauth_cond, new_auth, v.active_auth[t]))
        solver.add(v.reauth_hash_ok[t + 1] == (
            z3.If(
                reauth_cond,
                z3.BoolVal(True) if split_link else z3.Bool(f"base_rh_{t}"),
                v.reauth_hash_ok[t],
            )
        ))
        for e in range(3):
            solver.add(
                v.auth_retired[t + 1][e]
                == z3.If(
                    z3.And(reauth_cond, v.active_auth[t] == e),
                    True,
                    v.auth_retired[t][e],
                )
            )

        # Void & Capture totals
        solver.add(v.voided[t + 1] == z3.Or(v.voided[t], void_cond))
        capture_inc = z3.If(z3.Or(ship_cond, cap_consent_cond, opt_out_cond), v.amt[t], 0)
        solver.add(v.captured[t + 1] == v.captured[t] + capture_inc)

        # Delay notice state evolution
        solver.add(v.delay_round[t + 1] == z3.If(notice_cond, v.delay_round[t] + 1, v.delay_round[t]))
        solver.add(v.delay_days[t + 1] == z3.If(notice_cond, new_d_days, v.delay_days[t]))
        solver.add(v.is_definite[t + 1] == z3.If(notice_cond, new_is_def, v.is_definite[t]))
        solver.add(v.deadline_ts[t + 1] == z3.If(notice_cond, v.clock_ts[t] + 5, v.deadline_ts[t]))

        # Consent state evolution (in baseline, merchant can overwrite/inject unauthenticated or stale-auth consent!)
        solver.add(v.consent_choice[t + 1] == z3.If(consent_cond, new_choice, v.consent_choice[t]))
        solver.add(v.consent_signed[t + 1] == z3.If(consent_cond, new_sig, v.consent_signed[t]))
        solver.add(
            v.consent_auth[t + 1]
            == z3.If(
                consent_cond,
                v.active_auth[t] if split_link else z3.Int(f"any_cauth_{t}"),
                v.consent_auth[t],
            )
        )
        solver.add(v.consent_cents[t + 1] == z3.If(consent_cond, new_swap_cents, v.consent_cents[t]))
        solver.add(v.consent_is_swap[t + 1] == z3.If(consent_cond, new_choice == CH_SWAP, v.consent_is_swap[t]))

        # Append log & buyer STH checkpoint
        solver.add(v.log_len[t + 1] == v.log_len[t] + z3.If(consent_cond, 1, 0))
        solver.add(
            v.buyer_sth_seq[t + 1]
            == z3.If(
                consent_cond,
                v.log_len[t] + 1 if split_link else 0,  # Baseline gives buyer no external STH_k checkpoint
                v.buyer_sth_seq[t],
            )
        )

        # Item-2 settlement tracker
        settling_i2 = z3.And(
            z3.Or(
                z3.And(ship_cond, v.item_idx[t] == 2),
                cap_consent_cond,
                opt_out_cond,
            ),
            z3.Not(v.item2_settled[t]),
        )
        solver.add(v.item2_settled[t + 1] == z3.Or(v.item2_settled[t], settling_i2))
        solver.add(v.item2_settled_amt[t + 1] == z3.If(settling_i2, v.amt[t], v.item2_settled_amt[t]))
        solver.add(
            v.item2_settled_via_opt_out[t + 1]
            == z3.If(settling_i2, opt_out_cond, v.item2_settled_via_opt_out[t])
        )
        solver.add(
            v.item2_settled_with_sig[t + 1]
            == z3.If(
                settling_i2,
                z3.And(cap_consent_cond, v.consent_signed[t]),
                v.item2_settled_with_sig[t],
            )
        )
        solver.add(
            v.item2_settled_is_swap[t + 1]
            == z3.If(
                settling_i2,
                z3.Or(
                    z3.And(cap_consent_cond, v.consent_choice[t] == CH_SWAP),
                    z3.And(z3.Not(v.merkle_leaf_match[t]), ship_cond),
                    v.amt[t] != ITEM2_CENTS,
                ),
                v.item2_settled_is_swap[t],
            )
        )
        solver.add(
            v.item2_settled_auth_epoch[t + 1]
            == z3.If(settling_i2, used_auth, v.item2_settled_auth_epoch[t])
        )
        solver.add(
            v.item2_settled_reauth_ok[t + 1]
            == z3.If(
                settling_i2,
                z3.And(
                    used_auth == v.active_auth[t],
                    v.reauth_hash_ok[t],
                    z3.Implies(cap_consent_cond, v.consent_auth[t] == used_auth),
                ),
                v.item2_settled_reauth_ok[t],
            )
        )
        solver.add(
            v.item2_settled_round[t + 1]
            == z3.If(settling_i2, v.delay_round[t], v.item2_settled_round[t])
        )
        solver.add(
            v.item2_settled_days[t + 1]
            == z3.If(settling_i2, v.delay_days[t], v.item2_settled_days[t])
        )
        solver.add(
            v.item2_settled_definite[t + 1]
            == z3.If(settling_i2, v.is_definite[t], v.item2_settled_definite[t])
        )
        solver.add(
            v.item2_settled_consent_auth[t + 1]
            == z3.If(settling_i2, v.consent_auth[t], v.item2_settled_consent_auth[t])
        )

    # Arbitrator check for P4 (Tail Truncation Attack): merchant drops d >= 1 log entries at dispute time
    solver.add(v.dispute_tamper_drop >= 0, v.dispute_tamper_drop <= v.log_len[STEPS])
    remaining_len = v.log_len[STEPS] - v.dispute_tamper_drop
    if split_link:
        # Offline arbitrator compares surviving chain length against buyer-held STH_k checkpoint
        solver.add(v.arbitrator_accepts == (remaining_len >= v.buyer_sth_seq[STEPS]))
    else:
        # Server-only hash chain remains internally self-consistent under tail drop
        solver.add(v.arbitrator_accepts == (remaining_len >= 0))

    return v


def check_property(name: str, split_link: bool, build_bad_state) -> Dict[str, Any]:
    t0 = time.perf_counter()
    s = z3.Solver()
    v = build_trace(s, split_link=split_link)
    s.add(build_bad_state(v))
    res = s.check()
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    out: Dict[str, Any] = {
        "property": name,
        "model": "Split-Link" if split_link else "Baseline-CaaS",
        "result": str(res),
        "elapsed_ms": elapsed_ms,
    }
    if res == z3.sat:
        m = s.model()
        out["counterexample_summary"] = {
            "actions": [m.eval(v.action[t]).as_long() for t in range(STEPS)],
            "final_captured_cents": m.eval(v.captured[STEPS]).as_long(),
            "delay_round": m.eval(v.delay_round[STEPS]).as_long(),
            "delay_days": m.eval(v.delay_days[STEPS]).as_long(),
            "log_len": m.eval(v.log_len[STEPS]).as_long(),
            "tamper_drop": m.eval(v.dispute_tamper_drop).as_long(),
        }
    return out


def run_all() -> List[Dict[str, Any]]:
    # Negations of P1-P5 (sat == attack exists, unsat == verified up to depth STEPS)
    checks = [
        (
            "P1_No_Unconsented_Substitution_Or_Overprice",
            lambda v: z3.And(
                v.item2_settled[STEPS],
                v.delay_round[STEPS] >= 1,
                z3.Or(
                    # Settled without valid buyer sig (and not a valid Tier-1 opt-out)
                    z3.And(
                        z3.Not(v.item2_settled_with_sig[STEPS]),
                        z3.Not(v.item2_settled_via_opt_out[STEPS]),
                    ),
                    # Or settled swap price > original item budget or 0
                    z3.And(
                        v.item2_settled_is_swap[STEPS],
                        z3.Or(
                            v.item2_settled_amt[STEPS] <= 0,
                            v.item2_settled_amt[STEPS] > ITEM2_CENTS,
                        ),
                    ),
                ),
            ),
        ),
        (
            "P2_Reauth_Continuity",
            lambda v: z3.And(
                v.item2_settled[STEPS],
                z3.Or(v.active_auth[STEPS] >= 1, v.item2_settled_auth_epoch[STEPS] >= 1),
                z3.Not(v.item2_settled_reauth_ok[STEPS]),
            ),
        ),
        (
            "P3_FTC_Tier2_OptIn_Soundness",
            lambda v: z3.And(
                v.item2_settled[STEPS],
                v.item2_settled_via_opt_out[STEPS],
                z3.Or(
                    v.item2_settled_round[STEPS] >= 2,
                    v.item2_settled_days[STEPS] > 30,
                    z3.Not(v.item2_settled_definite[STEPS]),
                ),
            ),
        ),
        (
            "P4_Tail_Truncation_NonEquivocation",
            lambda v: z3.And(
                v.log_len[STEPS] >= 1,
                v.dispute_tamper_drop >= 1,
                v.arbitrator_accepts == True,
            ),
        ),
        (
            "P5_PostVoid_Or_OverCap_Safety",
            lambda v: z3.Or(
                v.captured[STEPS] > CAP_CENTS,
                z3.And(
                    v.voided[STEPS - 1],
                    v.captured[STEPS] > v.captured[STEPS - 1],
                ),
            ),
        ),
    ]

    results = []
    for mode in (False, True):
        for prop_name, pred in checks:
            results.append(check_property(prop_name, mode, pred))
    return results


if __name__ == "__main__":
    rows = run_all()
    for r in rows:
        print(f"{r['model']:14s} | {r['property']:44s} | {r['result']:5s} | {r['elapsed_ms']} ms")
