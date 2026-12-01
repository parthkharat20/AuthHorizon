"""Execute Tamarin Prover and Z3 formal verification models and save structured logs."""

from datetime import datetime, timezone
from pathlib import Path
import argparse
import json
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from formal import z3_protocol_check  # noqa: E402


LEMMA_RE = re.compile(
    r"^\s*([A-Za-z0-9_]+)\s*\((exists-trace|all-traces)\):\s*(verified|falsified|analysis incomplete).*?\((\d+)\s+steps\)",
    re.MULTILINE,
)
TIME_RE = re.compile(r"processing time:\s*([0-9.]+)s")


def run_tamarin(spthy_path: Path) -> dict:
    """Run tamarin-prover --prove on a .spthy file and parse summary counts."""
    t0 = time.perf_counter()
    proc = subprocess.run(
        ["tamarin-prover", "--prove", str(spthy_path)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    wall_s = round(time.perf_counter() - t0, 3)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    lemmas = [
        {
            "lemma": m.group(1),
            "quantifier": m.group(2),
            "status": m.group(3),
            "steps": int(m.group(4)),
        }
        for m in LEMMA_RE.finditer(combined)
    ]
    proc_match = TIME_RE.search(combined)
    wellformed_ok = "All wellformedness checks were successful." in combined
    has_warnings = "WARNING:" in combined

    return {
        "theory_file": str(spthy_path.relative_to(ROOT)),
        "exit_code": proc.returncode,
        "wellformedness_passed": wellformed_ok and not has_warnings,
        "tamarin_processing_seconds": float(proc_match.group(1)) if proc_match else None,
        "wall_seconds": wall_s,
        "lemmas": lemmas,
        "summary_tail": combined.splitlines()[-25:],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Tamarin & Z3 formal verification suite.")
    parser.add_argument(
        "--output",
        default="results/formal_verification.json",
        help="Path to write JSON output report.",
    )
    args = parser.parse_args()

    tamarin_ver = subprocess.run(
        ["tamarin-prover", "--version"], capture_output=True, text=True, check=False
    ).stdout.splitlines()

    naive_res = run_tamarin(ROOT / "formal" / "naive_split_capture.spthy")
    split_link_res = run_tamarin(ROOT / "formal" / "split_link.spthy")
    z3_rows = z3_protocol_check.run_all()

    report = {
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "tools": {
            "tamarin_prover": tamarin_ver[0].strip() if tamarin_ver else "unknown",
            "z3_bounded_horizon_steps": z3_protocol_check.STEPS,
        },
        "tamarin": {
            "naive_split_capture": naive_res,
            "split_link_protocol": split_link_res,
        },
        "z3_bounded": {
            "results": z3_rows,
            "baseline_attacks_found": sum(
                1 for r in z3_rows if r["model"] == "Baseline-CaaS" and r["result"] == "sat"
            ),
            "split_link_verified_unsat": sum(
                1 for r in z3_rows if r["model"] == "Split-Link" and r["result"] == "unsat"
            ),
        },
    }

    raw_out = Path(args.output)
    out_path = raw_out if raw_out.is_absolute() else (ROOT / raw_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Saved: {out_path}")
    for label, block in (("naive", naive_res), ("split_link", split_link_res)):
        print(f"Tamarin [{label}] wf_ok={block['wellformedness_passed']} time={block['tamarin_processing_seconds']}s")
        for lem in block["lemmas"]:
            print(f"  - {lem['lemma']} ({lem['quantifier']}): {lem['status']} ({lem['steps']} steps)")
    print(
        f"Z3 bounded (STEPS={z3_protocol_check.STEPS}): "
        f"baseline_sat={report['z3_bounded']['baseline_attacks_found']}/5, "
        f"split_link_unsat={report['z3_bounded']['split_link_verified_unsat']}/5"
    )


if __name__ == "__main__":
    main()
