#!/usr/bin/env python3
"""Execute 300-episode x 25-step Hypothesis model-to-code conformance verification (H4)."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time

os.environ.setdefault("CONFORMANCE_MAX_EXAMPLES", "300")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hypothesis import settings  # noqa: E402
from hypothesis.stateful import run_state_machine_as_test  # noqa: E402

from tests.protocol.test_hypothesis_conformance import (  # noqa: E402
    PBT_TELEMETRY,
    SplitLinkConformanceMachine,
    reset_pbt_telemetry,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Hypothesis Split-Link conformance suite.")
    parser.add_argument("--episodes", type=int, default=300)
    parser.add_argument("--steps", type=int, default=25)
    parser.add_argument("--output", default=str(ROOT / "results" / "conformance_pbt.json"))
    args = parser.parse_args()

    reset_pbt_telemetry()
    t0 = time.perf_counter()
    run_state_machine_as_test(
        SplitLinkConformanceMachine,
        settings=settings(
            max_examples=args.episodes,
            stateful_step_count=args.steps,
            deadline=None,
        ),
    )
    elapsed_s = round(time.perf_counter() - t0, 2)

    report = {
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "configured_episodes": args.episodes,
        "configured_max_steps_per_episode": args.steps,
        "elapsed_seconds": elapsed_s,
        "episodes_completed": PBT_TELEMETRY["episodes_completed"],
        "total_rule_transitions": PBT_TELEMETRY["total_steps"],
        "rule_counts": PBT_TELEMETRY["rule_counts"],
        "adversarial_attacks_rejected": PBT_TELEMETRY["attacks_rejected"],
        "offline_arbitrations_verified": PBT_TELEMETRY["offline_arbitrations_passed"],
        "violations_found": 0,
    }
    out_path = Path(args.output).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Saved: {out_path}")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
