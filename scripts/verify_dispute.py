#!/usr/bin/env python3
"""
Standalone Zero-Trust Offline Dispute Arbitrator for Split-Link Bundles

Adjudicates a merchant-exported evidence bundle strictly from public Ed25519
keys and optional buyer-held witness checkpoints (`STH_k`)—with zero database,
FastAPI server, or merchant secret access.

Exit codes:
  0: Evidence bundle, monetary conservation, FTC compliance, and buyer checkpoints valid.
  1: Cryptographic tamper, key confusion, unconsented swap, FTC violation,
     equivocation, or tail truncation proven.
  2: File I/O or malformed JSON input error.
"""

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.protocol.arbitrator import DisputeVerdict, verify_dispute_bundle  # noqa: E402


def _load_checkpoints(raw: Any) -> List[Dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [dict(item) for item in raw]
    if isinstance(raw, dict):
        if "checkpoints" in raw and isinstance(raw["checkpoints"], list):
            return [dict(item) for item in raw["checkpoints"]]
        if "sth" in raw and "sig_m" in raw:
            return [dict(raw)]
    raise ValueError("Checkpoints JSON must be a list of {'sth': ..., 'sig_m': ...} objects or a single checkpoint")


def arbitrate_files(
    *,
    bundle_path: Path,
    checkpoints_path: Optional[Path] = None,
    pk_merchant: Optional[str] = None,
    pk_buyer: Optional[str] = None,
) -> DisputeVerdict:
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    order_meta = bundle.get("order") or {}
    auth_commit = bundle.get("auth_commit") or {}

    pk_m = pk_merchant or order_meta.get("merchant_pubkey") or auth_commit.get("pk_m") or ""
    pk_b = pk_buyer or order_meta.get("buyer_pubkey") or auth_commit.get("pk_b") or ""

    cps: List[Dict[str, Any]] = []
    if checkpoints_path is not None:
        raw_cp = json.loads(checkpoints_path.read_text(encoding="utf-8"))
        cps = _load_checkpoints(raw_cp)

    return verify_dispute_bundle(pk_m, pk_b, bundle, cps)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Zero-trust offline Split-Link dispute arbitrator."
    )
    parser.add_argument("--bundle", required=True, help="Path to evidence bundle JSON file.")
    parser.add_argument(
        "--checkpoints",
        default=None,
        help="Optional path to buyer-held witness checkpoints JSON (`STH_k`).",
    )
    parser.add_argument("--pk-merchant", default=None, help="Explicit Merchant Ed25519 public key hex.")
    parser.add_argument("--pk-buyer", default=None, help="Explicit Buyer Ed25519 public key hex.")
    parser.add_argument("--json", action="store_true", help="Print structured JSON verdict.")
    args = parser.parse_args()

    try:
        verdict = arbitrate_files(
            bundle_path=Path(args.bundle),
            checkpoints_path=Path(args.checkpoints) if args.checkpoints else None,
            pk_merchant=args.pk_merchant,
            pk_buyer=args.pk_buyer,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        if args.json:
            print(json.dumps({"valid": False, "code": "INPUT_ERROR", "reason": str(exc)}, indent=2))
        else:
            print(f"INPUT_ERROR: {exc}", file=sys.stderr)
        return 2

    payload = {
        "valid": verdict.valid,
        "code": verdict.code,
        "reason": verdict.reason,
        "checked_consents": verdict.checked_consents,
        "verified_checkpoints": verdict.verified_checkpoints,
        "details": verdict.details,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        status = "PASS" if verdict.valid else "REJECT"
        print(
            f"[{status}] {verdict.code}: {verdict.reason} "
            f"(consents={verdict.checked_consents}, checkpoints={verdict.verified_checkpoints})"
        )
    return 0 if verdict.valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
