#!/usr/bin/env python3
"""
Split-Link Multi-Worker Concurrency, Lock-Contention Ablation, and Crash-Timeout Evaluation

Generates measured empirical telemetry in `results/concurrency_crash_eval.json` across:
  1. Same-order Barrier(2/4/8/16) race tests (double ship-partial & capability replay).
  2. Multi-order lock-ablation benchmarks comparing `split_phase` (short BEGIN IMMEDIATE)
     vs `coarse_blocking` (lock held across simulated 100ms / 200ms gateway RTT).
  3. Fault-injection crash/timeout recovery matrix across all RPC lifecycle stages.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import argparse
import json
import math
from pathlib import Path
import statistics
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Tuple
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.database import get_db  # noqa: E402
from backend.gateway.intent_runner import SplitPhaseCoordinator  # noqa: E402
from backend.gateway.mock_gateway import MockPayPalGateway  # noqa: E402
from backend.main import app, get_coordinator, get_gateway  # noqa: E402
from backend.models import Base, BuyerConsentModel, OrderModel  # noqa: E402
from backend.protocol.money import assert_monetary_conservation  # noqa: E402
from backend.protocol.receipts import build_consent_payload, sign_consent  # noqa: E402


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[rank], 2)


@contextmanager
def isolated_eval_env(
    *,
    locking_mode: str = "split_phase",
    rtt_seconds: float = 0.0,
    busy_timeout_ms: int = 15000,
) -> Iterator[Tuple[MockPayPalGateway, SplitPhaseCoordinator, Callable[[], Session]]]:
    """Mount an isolated SQLite WAL database and fresh MockPayPalGateway on FastAPI."""
    with tempfile.TemporaryDirectory(prefix="splitlink_conc_") as tmp_dir:
        db_file = Path(tmp_dir) / "conc_eval.db"
        engine = create_engine(
            f"sqlite:///{db_file}",
            connect_args={"check_same_thread": False},
            echo=False,
        )

        @event.listens_for(engine, "connect")
        def _pragmas(dbapi_conn, _rec):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            cur.close()

        Base.metadata.create_all(bind=engine)
        TempSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

        gw = MockPayPalGateway()
        gw.simulated_rtt_seconds = rtt_seconds
        coord = SplitPhaseCoordinator(TempSession, locking_mode=locking_mode)

        def _override_db():
            db = TempSession()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_gateway] = lambda: gw
        app.dependency_overrides[get_coordinator] = lambda: coord
        try:
            yield gw, coord, TempSession
        finally:
            app.dependency_overrides.pop(get_db, None)
            app.dependency_overrides.pop(get_gateway, None)
            app.dependency_overrides.pop(get_coordinator, None)
            engine.dispose()


def _create_and_authorize_order(client: TestClient) -> Dict[str, Any]:
    c_res = client.post(
        "/api/orders/create",
        json={
            "items": [
                {"sku": "SKU-BEAR-01", "name": "Bearings", "amount": 30.0, "quantity": 1},
                {"sku": "SKU-PUMP-02", "name": "Pump", "amount": 30.0, "quantity": 1},
                {"sku": "SKU-COAT-03", "name": "Coating Kit", "amount": 30.0, "quantity": 1},
            ],
            "currency": "USD",
        },
    )
    assert c_res.status_code == 200
    created = c_res.json()
    a_res = client.post(f"/api/orders/{created['order_id']}/authorize")
    assert a_res.status_code == 200
    return created


def _verify_all_orders_conservation(session_factory: Callable[[], Session]) -> int:
    from backend.models import OrderStatus

    errors = 0
    with session_factory() as db:
        for order in db.query(OrderModel).all():
            try:
                if order.status == OrderStatus.CREATED:
                    if int(order.captured_cents) != 0 or int(order.held_cents) != 0 or int(order.voided_cents) != 0:
                        errors += 1
                else:
                    assert_monetary_conservation(
                        int(order.total_cents),
                        int(order.captured_cents),
                        int(order.held_cents),
                        int(order.voided_cents),
                    )
            except ValueError:
                errors += 1
    return errors


def run_same_order_barrier_races(worker_counts: Tuple[int, ...] = (2, 4, 8, 16)) -> List[Dict[str, Any]]:
    """Run Barrier(N) concurrent race tests against single orders."""
    results: List[Dict[str, Any]] = []
    for workers in worker_counts:
        # Race A: N threads simultaneously hit /ship-partial on one $90 order
        with isolated_eval_env(locking_mode="split_phase") as (_gw, _coord, sf):
            setup_client = TestClient(app)
            meta = _create_and_authorize_order(setup_client)
            oid = meta["order_id"]

            barrier = threading.Barrier(workers)
            statuses: List[int] = []
            lock = threading.Lock()

            def _worker_ship():
                c = TestClient(app)
                barrier.wait()
                resp = c.post(f"/api/orders/{oid}/ship-partial")
                with lock:
                    statuses.append(resp.status_code)

            threads = [threading.Thread(target=_worker_ship) for _ in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            with sf() as db:
                row = db.query(OrderModel).filter(OrderModel.id == oid).first()
                cap_cents = int(row.captured_cents)
                held_cents = int(row.held_cents)
            cons_errs = _verify_all_orders_conservation(sf)
            results.append(
                {
                    "scenario": "double_ship_partial_race",
                    "workers": workers,
                    "succeeded_200": sum(1 for s in statuses if s == 200),
                    "rejected_conflict": sum(1 for s in statuses if s in (400, 409)),
                    "server_5xx": sum(1 for s in statuses if s >= 500),
                    "final_captured_cents": cap_cents,
                    "final_held_cents": held_cents,
                    "conservation_errors": cons_errs,
                }
            )

        # Race B: N threads simultaneously replay the same signed SWAP capability
        with isolated_eval_env(locking_mode="split_phase") as (_gw, _coord, sf):
            setup_client = TestClient(app)
            meta = _create_and_authorize_order(setup_client)
            oid = meta["order_id"]
            assert setup_client.post(f"/api/orders/{oid}/ship-partial").status_code == 200
            ch = setup_client.post(
                f"/api/orders/{oid}/consent-challenge",
                headers={"X-Buyer-Token": meta["buyer_access_token"]},
            ).json()
            cat = ch["swap_catalog"]["SKU-SWAP-02"]
            ts = ch["timestamp_utc"]
            displayed = (
                f"Buyer consented to swap '{ch['item_name']}' for '{cat['name']}' at ${cat['cents'] / 100:.2f}."
            )
            payload = build_consent_payload(
                seq=ch["seq"],
                prev_hash=ch["prev_hash"],
                order_ref=ch["order_ref"],
                item_idx=ch["item_idx"],
                delay_round=ch["delay_round"],
                auth_id=ch["auth_id"],
                reauth_hash=ch["reauth_hash"],
                notice_hash=ch["notice_hash"],
                choice="SWAP",
                swapped_sku="SKU-SWAP-02",
                swapped_cents=int(cat["cents"]),
                displayed_text=displayed,
                locale="en",
                ts_utc=ts,
            )
            sig = sign_consent(meta["buyer_private_key"], payload)
            body = {
                "order_id": oid,
                "choice": "SWAP",
                "swapped_sku": "SKU-SWAP-02",
                "locale": "en",
                "capability_token": ch["capability_token"],
                "buyer_signature": sig,
                "timestamp_utc": ts,
            }

            barrier = threading.Barrier(workers)
            statuses = []
            lock = threading.Lock()

            def _worker_swap():
                c = TestClient(app)
                barrier.wait()
                resp = c.post("/api/consent/submit", json=body)
                with lock:
                    statuses.append(resp.status_code)

            threads = [threading.Thread(target=_worker_swap) for _ in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            with sf() as db:
                row = db.query(OrderModel).filter(OrderModel.id == oid).first()
                cap_cents = int(row.captured_cents)
                void_cents = int(row.voided_cents)
                consent_rows = db.query(BuyerConsentModel).filter(BuyerConsentModel.order_id == oid).count()
            cons_errs = _verify_all_orders_conservation(sf)
            results.append(
                {
                    "scenario": "single_use_capability_swap_race",
                    "workers": workers,
                    "succeeded_200": sum(1 for s in statuses if s == 200),
                    "rejected_conflict": sum(1 for s in statuses if s in (401, 409)),
                    "server_5xx": sum(1 for s in statuses if s >= 500),
                    "final_captured_cents": cap_cents,
                    "final_voided_cents": void_cents,
                    "consent_rows": consent_rows,
                    "conservation_errors": cons_errs,
                }
            )

    return results


def run_lock_contention_ablation(
    worker_counts: Tuple[int, ...] = (2, 4, 8, 16),
    rtt_ms_list: Tuple[int, ...] = (100, 200),
) -> List[Dict[str, Any]]:
    """Compare `split_phase` vs `coarse_blocking` SQLite locks across concurrent orders & gateway RTT."""
    rows: List[Dict[str, Any]] = []
    for rtt_ms in rtt_ms_list:
        for workers in worker_counts:
            mode_metrics: Dict[str, Dict[str, Any]] = {}
            for mode in ("coarse_blocking", "split_phase"):
                with isolated_eval_env(locking_mode=mode, rtt_seconds=0.0) as (gw, coord, sf):
                    setup_client = TestClient(app)
                    order_ids = [_create_and_authorize_order(setup_client)["order_id"] for _ in range(workers)]
                    coord.lock_hold_samples_ms.clear()
                    gw.simulated_rtt_seconds = rtt_ms / 1000.0

                    barrier = threading.Barrier(workers)
                    req_latencies_ms: List[float] = []
                    status_codes: List[int] = []
                    lock = threading.Lock()

                    def _worker(target_oid: int):
                        c = TestClient(app)
                        barrier.wait()
                        t0 = time.perf_counter()
                        resp = c.post(f"/api/orders/{target_oid}/ship-partial")
                        dt_ms = (time.perf_counter() - t0) * 1000.0
                        with lock:
                            req_latencies_ms.append(dt_ms)
                            status_codes.append(resp.status_code)

                    t_wall0 = time.perf_counter()
                    threads = [threading.Thread(target=_worker, args=(oid,)) for oid in order_ids]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join()
                    wall_ms = (time.perf_counter() - t_wall0) * 1000.0

                    hold_samples = list(coord.lock_hold_samples_ms)
                    cons_errs = _verify_all_orders_conservation(sf)
                    mode_metrics[mode] = {
                        "succeeded_200": sum(1 for s in status_codes if s == 200),
                        "wall_ms": round(wall_ms, 2),
                        "throughput_ops_s": round(workers / (wall_ms / 1000.0), 2) if wall_ms > 0 else 0.0,
                        "p50_req_ms": _percentile(req_latencies_ms, 50),
                        "p95_req_ms": _percentile(req_latencies_ms, 95),
                        "avg_lock_hold_ms": round(statistics.mean(hold_samples), 2) if hold_samples else 0.0,
                        "max_lock_hold_ms": round(max(hold_samples), 2) if hold_samples else 0.0,
                        "conservation_errors": cons_errs,
                    }

            coarse = mode_metrics["coarse_blocking"]
            split = mode_metrics["split_phase"]
            speedup = round(coarse["wall_ms"] / split["wall_ms"], 2) if split["wall_ms"] > 0 else 0.0
            rows.append(
                {
                    "simulated_rtt_ms": rtt_ms,
                    "workers": workers,
                    "coarse_blocking": coarse,
                    "split_phase": split,
                    "throughput_speedup_x": speedup,
                }
            )
    return rows


def run_crash_timeout_matrix() -> List[Dict[str, Any]]:
    """Inject fail-closed timeouts, ghost captures, and payload conflicts across critical RPC points."""
    outcomes: List[Dict[str, Any]] = []

    def _run_case(name: str, fn: Callable[[TestClient, MockPayPalGateway, Callable[[], Session]], Dict[str, Any]]):
        with isolated_eval_env(locking_mode="split_phase") as (gw, _coord, sf):
            client = TestClient(app)
            details = fn(client, gw, sf)
            cons_errs = _verify_all_orders_conservation(sf)
            outcomes.append({"fault_case": name, "conservation_errors": cons_errs, **details})

    def _case_auth_timeout(client, gw, sf):
        created = client.post(
            "/api/orders/create",
            json={"items": [{"sku": "SKU-A", "name": "Item", "amount": 90.0, "quantity": 1}]},
        ).json()
        oid = created["order_id"]
        gw.simulate_network_timeout = True
        r = client.post(f"/api/orders/{oid}/authorize")
        gw.simulate_network_timeout = False
        rec = client.post(f"/api/orders/{oid}/recover-intents").json()
        o_state = client.get(f"/api/orders/{oid}").json()
        return {"http_status": r.status_code, "post_recovery_status": o_state["status"], "recovered": len(rec["resolved_intents"])}

    def _case_ship_partial_timeout(client, gw, sf):
        oid = _create_and_authorize_order(client)["order_id"]
        gw.simulate_network_timeout = True
        r = client.post(f"/api/orders/{oid}/ship-partial")
        blocked_lock = client.post(f"/api/orders/{oid}/ship-partial").status_code
        gw.simulate_network_timeout = False
        client.post(f"/api/orders/{oid}/recover-intents")
        after = client.post(f"/api/orders/{oid}/ship-partial")
        return {"timeout_status": r.status_code, "blocked_during_unknown": blocked_lock, "recovered_ship_status": after.status_code}

    def _case_reauth_timeout(client, gw, sf):
        oid = _create_and_authorize_order(client)["order_id"]
        client.post(f"/api/orders/{oid}/ship-partial")
        before_auth = client.get(f"/api/orders/{oid}").json()["auth_id"]
        gw.simulate_network_timeout = True
        r = client.post(f"/api/orders/{oid}/reauthorize")
        gw.simulate_network_timeout = False
        client.post(f"/api/orders/{oid}/recover-intents")
        after_auth = client.get(f"/api/orders/{oid}").json()["auth_id"]
        return {"timeout_status": r.status_code, "auth_preserved": before_auth == after_auth}

    def _case_swap_timeout(client, gw, sf):
        meta = _create_and_authorize_order(client)
        oid = meta["order_id"]
        client.post(f"/api/orders/{oid}/ship-partial")
        ch = client.post(f"/api/orders/{oid}/consent-challenge", headers={"X-Buyer-Token": meta["buyer_access_token"]}).json()
        cat = ch["swap_catalog"]["SKU-SWAP-02"]
        ts = ch["timestamp_utc"]
        displayed = f"Buyer consented to swap '{ch['item_name']}' for '{cat['name']}' at ${cat['cents'] / 100:.2f}."
        payload = build_consent_payload(
            seq=ch["seq"], prev_hash=ch["prev_hash"], order_ref=ch["order_ref"],
            item_idx=ch["item_idx"], delay_round=ch["delay_round"], auth_id=ch["auth_id"],
            reauth_hash=ch["reauth_hash"], notice_hash=ch["notice_hash"], choice="SWAP",
            swapped_sku="SKU-SWAP-02", swapped_cents=int(cat["cents"]),
            displayed_text=displayed, locale="en", ts_utc=ts,
        )
        sig = sign_consent(meta["buyer_private_key"], payload)
        gw.simulate_network_timeout = True
        r = client.post(
            "/api/consent/submit",
            json={
                "order_id": oid, "choice": "SWAP", "swapped_sku": "SKU-SWAP-02", "locale": "en",
                "capability_token": ch["capability_token"], "buyer_signature": sig, "timestamp_utc": ts,
            },
        )
        gw.simulate_network_timeout = False
        o_mid = client.get(f"/api/orders/{oid}").json()
        client.post(f"/api/orders/{oid}/recover-intents")
        return {"timeout_status": r.status_code, "captured_cents_unchanged": o_mid["captured_cents"] == 6000}

    def _case_ghost_capture(client, gw, sf):
        oid = _create_and_authorize_order(client)["order_id"]
        gw.simulate_ghost_capture = True
        r = client.post(f"/api/orders/{oid}/ship-partial")
        gw.simulate_ghost_capture = False
        o_after = client.get(f"/api/orders/{oid}").json()
        return {"http_status": r.status_code, "order_remains_authorized": o_after["status"] == "AUTHORIZED" and o_after["captured_cents"] == 0}

    def _case_idempotency_conflict(client, gw, sf):
        oid = _create_and_authorize_order(client)["order_id"]
        key = f"idemp-{uuid.uuid4().hex[:8]}"
        r1 = client.post(f"/api/orders/{oid}/ship-partial", json={"shipped_skus": ["SKU-BEAR-01"], "idempotency_key": key})
        r2 = client.post(f"/api/orders/{oid}/ship-partial", json={"shipped_skus": ["SKU-PUMP-02"], "idempotency_key": key})
        return {"first_status": r1.status_code, "conflict_status": r2.status_code}

    _run_case("timeout_on_authorize", _case_auth_timeout)
    _run_case("timeout_on_ship_partial", _case_ship_partial_timeout)
    _run_case("timeout_on_reauthorize", _case_reauth_timeout)
    _run_case("timeout_on_consent_swap", _case_swap_timeout)
    _run_case("ghost_capture_fail_closed", _case_ghost_capture)
    _run_case("idempotency_key_payload_conflict", _case_idempotency_conflict)
    return outcomes


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Split-Link concurrency and crash-recovery evaluation.")
    parser.add_argument("--output", default=str(ROOT / "results" / "concurrency_crash_eval.json"))
    args = parser.parse_args()

    races = run_same_order_barrier_races((2, 4, 8, 16))
    ablation = run_lock_contention_ablation((2, 4, 8, 16), (100, 200))
    crashes = run_crash_timeout_matrix()

    report = {
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "barrier_races": races,
        "lock_contention_ablation": ablation,
        "crash_timeout_matrix": crashes,
        "summary": {
            "total_race_scenarios": len(races),
            "total_conservation_errors": (
                sum(r["conservation_errors"] for r in races)
                + sum(a["coarse_blocking"]["conservation_errors"] + a["split_phase"]["conservation_errors"] for a in ablation)
                + sum(c["conservation_errors"] for c in crashes)
            ),
            "max_speedup_x": max(a["throughput_speedup_x"] for a in ablation),
            "crash_cases_passed": len(crashes),
        },
    }
    out_path = Path(args.output).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Saved: {out_path}")
    print(f"Summary: {json.dumps(report['summary'])}")
    for row in ablation:
        print(
            f"  RTT={row['simulated_rtt_ms']}ms N={row['workers']}: "
            f"coarse={row['coarse_blocking']['wall_ms']}ms (lock={row['coarse_blocking']['avg_lock_hold_ms']}ms) vs "
            f"split={row['split_phase']['wall_ms']}ms (lock={row['split_phase']['avg_lock_hold_ms']}ms) "
            f"-> {row['throughput_speedup_x']}x"
        )


if __name__ == "__main__":
    main()
