"""CLI integration tests for standalone zero-trust arbitrator scripts/verify_dispute.py."""

import json
from pathlib import Path
import subprocess
import sys

from tests.protocol.test_protocol_core import _build_full_valid_bundle

ROOT = Path(__file__).resolve().parent.parent.parent
CLI = ROOT / "scripts" / "verify_dispute.py"


def _run_cli(args: list[str]) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, str(CLI), *args, "--json"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout)


def test_cli_arbitrator_valid_and_tamper_modes(tmp_path: Path) -> None:
    pk_m, pk_b, bundle, cps = _build_full_valid_bundle()
    bundle_file = tmp_path / "bundle.json"
    cp_file = tmp_path / "checkpoints.json"
    bundle_file.write_text(json.dumps(bundle), encoding="utf-8")
    cp_file.write_text(json.dumps(cps), encoding="utf-8")

    # 1. Valid bundle + valid buyer STH checkpoint -> exit 0
    rc, res = _run_cli(["--bundle", str(bundle_file), "--checkpoints", str(cp_file), "--pk-merchant", pk_m, "--pk-buyer", pk_b])
    assert rc == 0 and res["valid"] is True and res["code"] == "VALID_DISPUTE_BUNDLE"
    assert res["checked_consents"] == 2 and res["verified_checkpoints"] == 1

    # 2. Tail-truncated merchant bundle -> exit 1 + TAIL_TRUNCATION_PROVEN
    trunc_file = tmp_path / "truncated.json"
    trunc_file.write_text(json.dumps({**bundle, "consent_records": bundle["consent_records"][:1]}), encoding="utf-8")
    rc_t, res_t = _run_cli(["--bundle", str(trunc_file), "--checkpoints", str(cp_file), "--pk-merchant", pk_m, "--pk-buyer", pk_b])
    assert rc_t == 1 and res_t["valid"] is False and res_t["code"] == "TAIL_TRUNCATION_PROVEN"

    # 3. Missing file -> exit 2
    rc_m, res_m = _run_cli(["--bundle", str(tmp_path / "missing.json")])
    assert rc_m == 2 and res_m["code"] == "INPUT_ERROR"
