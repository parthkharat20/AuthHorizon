"""Pytest verification of multi-worker Barrier races, lock ablation, and crash recovery."""

from scripts.run_concurrency_eval import (
    run_crash_timeout_matrix,
    run_lock_contention_ablation,
    run_same_order_barrier_races,
)


def test_barrier_races_guarantee_single_winner_and_zero_conservation_drift() -> None:
    races = run_same_order_barrier_races((2, 4, 8))
    assert len(races) == 6
    for r in races:
        assert r["succeeded_200"] == 1, r
        assert r["rejected_conflict"] == r["workers"] - 1, r
        assert r["server_5xx"] == 0, r
        assert r["conservation_errors"] == 0, r


def test_split_phase_eliminates_coarse_lock_serialization_under_rtt() -> None:
    rows = run_lock_contention_ablation((8,), (50,))
    row = rows[0]
    assert row["coarse_blocking"]["conservation_errors"] == 0
    assert row["coarse_blocking"]["succeeded_200"] == 8
    assert row["split_phase"]["conservation_errors"] == 0
    assert row["split_phase"]["succeeded_200"] == 8
    assert row["split_phase"]["avg_lock_hold_ms"] < 15.0
    assert row["coarse_blocking"]["avg_lock_hold_ms"] >= 50.0
    assert row["throughput_speedup_x"] >= 2.0


def test_crash_timeout_and_conflict_matrix() -> None:
    cases = {c["fault_case"]: c for c in run_crash_timeout_matrix()}
    assert cases["timeout_on_authorize"]["http_status"] == 504
    assert cases["timeout_on_authorize"]["post_recovery_status"] == "CREATED"
    assert cases["timeout_on_ship_partial"]["timeout_status"] == 504
    assert cases["timeout_on_ship_partial"]["blocked_during_unknown"] == 409
    assert cases["timeout_on_ship_partial"]["recovered_ship_status"] == 200
    assert cases["timeout_on_reauthorize"]["auth_preserved"] is True
    assert cases["timeout_on_consent_swap"]["captured_cents_unchanged"] is True
    assert cases["ghost_capture_fail_closed"]["order_remains_authorized"] is True
    assert cases["idempotency_key_payload_conflict"]["conflict_status"] == 409
    assert all(c["conservation_errors"] == 0 for c in cases.values())
