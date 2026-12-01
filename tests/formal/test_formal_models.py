"""Regression tests for Z3 bounded verification, Tamarin theory well-formedness, and parser helpers."""

from pathlib import Path
import shutil
import subprocess

import pytest

from formal import sanity_z3, z3_protocol_check
from scripts import run_formal_checks

ROOT = Path(__file__).resolve().parent.parent.parent


@pytest.fixture(scope="module")
def z3_suite_results() -> list[dict]:
    return z3_protocol_check.run_all()


def test_z3_conservation_sanity() -> None:
    assert sanity_z3.verify_conservation_sanity() is True


def test_z3_baseline_finds_all_five_attacks(z3_suite_results: list[dict]) -> None:
    baseline = [r for r in z3_suite_results if r["model"] == "Baseline-CaaS"]
    assert len(baseline) == 5
    expected_props = {
        "P1_No_Unconsented_Substitution_Or_Overprice",
        "P2_Reauth_Continuity",
        "P3_FTC_Tier2_OptIn_Soundness",
        "P4_Tail_Truncation_NonEquivocation",
        "P5_PostVoid_Or_OverCap_Safety",
    }
    assert {r["property"] for r in baseline} == expected_props
    assert all(r["result"] == "sat" for r in baseline)


def test_z3_split_link_verifies_all_five_unsat(z3_suite_results: list[dict]) -> None:
    split_link = [r for r in z3_suite_results if r["model"] == "Split-Link"]
    assert len(split_link) == 5
    assert all(r["result"] == "unsat" for r in split_link)


def test_run_formal_checks_parser_patterns() -> None:
    sample_output = """
  processing time: 16.85s

  exec_honest_swap_after_reauth (exists-trace): verified (25 steps)
  P1_no_unconsented_swap_fails (all-traces): falsified - found trace (7 steps)
  P1_delegated_dynamic_linking (all-traces): verified (111 steps)
"""
    parsed = [
        (m.group(1), m.group(2), m.group(3), int(m.group(4)))
        for m in run_formal_checks.LEMMA_RE.finditer(sample_output)
    ]
    assert parsed == [
        ("exec_honest_swap_after_reauth", "exists-trace", "verified", 25),
        ("P1_no_unconsented_swap_fails", "all-traces", "falsified", 7),
        ("P1_delegated_dynamic_linking", "all-traces", "verified", 111),
    ]
    tmatch = run_formal_checks.TIME_RE.search(sample_output)
    assert tmatch is not None and float(tmatch.group(1)) == 16.85


def test_tamarin_theories_wellformed_and_sanity_proven() -> None:
    if shutil.which("tamarin-prover") is None:
        pytest.skip("tamarin-prover binary not installed")

    sanity = run_formal_checks.run_tamarin(ROOT / "formal" / "sanity_tamarin.spthy")
    assert sanity["exit_code"] == 0
    assert sanity["wellformedness_passed"] is True
    assert {lem["lemma"]: lem["status"] for lem in sanity["lemmas"]} == {
        "sanity_honest_trace": "verified",
        "sanity_unforgeable_commit": "verified",
    }

    for spthy_name in ("naive_split_capture.spthy", "split_link.spthy"):
        proc = subprocess.run(
            ["tamarin-prover", str(ROOT / "formal" / spthy_name)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        assert proc.returncode == 0
        assert "All wellformedness checks were successful." in combined
        assert "WARNING:" not in combined
