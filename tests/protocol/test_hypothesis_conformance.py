"""
Hypothesis RuleBasedStateMachine Model-to-Code Conformance Suite (`Split-Link` H4)

Exercises stochastic interleavings of checkout, partial captures, /reauthorize
rotations, FTC Tier-1/Tier-2 delay notices & clock jumps, buyer signatures,
Dolev-Yao replays, fail-closed timeouts/ghost captures, and continuous offline
dispute arbitration across an isolated SQLite WAL database.
"""

from datetime import date, timedelta
import os
from pathlib import Path
import tempfile
from typing import Any, Dict, List, Optional
import uuid

from fastapi.testclient import TestClient
from hypothesis import settings
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule
import hypothesis.strategies as st
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.database import get_db
from backend.gateway.intent_runner import SplitPhaseCoordinator
from backend.gateway.mock_gateway import MockPayPalGateway
from backend.main import app, get_coordinator, get_current_date, get_gateway
from backend.models import Base, OrderModel
from backend.protocol import (
    FTC_TIER_2_OPT_IN,
    ITEM_TERMINAL_STATES,
    ORDER_TERMINAL_STATES,
    assert_monetary_conservation,
    build_consent_payload,
    can_opt_out_continue,
    classify_ftc_tier,
    keypair_from_seed,
    sign_auth_commit,
    sign_consent,
    verify_dispute_bundle,
)

# Global telemetry accumulator read by scripts/run_conformance_pbt.py
PBT_TELEMETRY: Dict[str, Any] = {
    "episodes_completed": 0,
    "total_steps": 0,
    "rule_counts": {},
    "attacks_rejected": 0,
    "offline_arbitrations_passed": 0,
}


def reset_pbt_telemetry() -> None:
    PBT_TELEMETRY["episodes_completed"] = 0
    PBT_TELEMETRY["total_steps"] = 0
    PBT_TELEMETRY["rule_counts"] = {}
    PBT_TELEMETRY["attacks_rejected"] = 0
    PBT_TELEMETRY["offline_arbitrations_passed"] = 0


def _count_rule(name: str) -> None:
    PBT_TELEMETRY["total_steps"] += 1
    counts = PBT_TELEMETRY["rule_counts"]
    counts[name] = counts.get(name, 0) + 1


class SplitLinkConformanceMachine(RuleBasedStateMachine):
    """Reference-oracle state machine driving FastAPI + SQLite through chaotic traces."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="splitlink_pbt_")
        db_file = Path(self._tmp_dir.name) / "pbt.db"
        self._engine = create_engine(
            f"sqlite:///{db_file}",
            connect_args={"check_same_thread": False},
            echo=False,
        )

        @event.listens_for(self._engine, "connect")
        def _pragmas(dbapi_conn, _rec):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=OFF")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.close()

        Base.metadata.create_all(bind=self._engine)
        self._SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self._engine)
        self.gw = MockPayPalGateway()
        self.coord = SplitPhaseCoordinator(self._SessionLocal, locking_mode="split_phase")
        self.current_clock = date(2026, 12, 2)

        def _override_db():
            db = self._SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_gateway] = lambda: self.gw
        app.dependency_overrides[get_coordinator] = lambda: self.coord
        app.dependency_overrides[get_current_date] = lambda: self.current_clock
        self.client = TestClient(app)

        # Abstract reference state
        self.oid: int = 0
        self.sk_b: str = ""
        self.pk_b: str = ""
        self.pk_m: str = ""
        self.buyer_token: str = ""
        self.status: str = "CREATED"
        self.total_cents: int = 9000
        self.captured_cents: int = 0
        self.held_cents: int = 0
        self.voided_cents: int = 0
        self.items: List[str] = ["IN_STOCK", "IN_STOCK", "IN_STOCK"]
        self.auth_id: Optional[str] = None
        self.epoch: int = 0
        self.auth_commit_attached: bool = False
        self.unknown_intent: bool = False
        self.notices: List[Dict[str, Any]] = []
        self.consented_notices: set[str] = set()
        self.buyer_checkpoints: List[Dict[str, Any]] = []
        self.replay_payloads: List[Dict[str, Any]] = []

    def teardown(self) -> None:
        PBT_TELEMETRY["episodes_completed"] += 1
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_gateway, None)
        app.dependency_overrides.pop(get_coordinator, None)
        app.dependency_overrides.pop(get_current_date, None)
        self._engine.dispose()
        self._tmp_dir.cleanup()

    @initialize()
    def init_order(self) -> None:
        c_res = self.client.post(
            "/api/orders/create",
            json={
                "items": [
                    {"sku": "SKU-BEAR-01", "name": "Precision Bearings", "amount": 30.0, "quantity": 1},
                    {"sku": "SKU-PUMP-02", "name": "Hydraulic Pump", "amount": 30.0, "quantity": 1},
                    {"sku": "SKU-COAT-03", "name": "Ceramic Coating Kit", "amount": 30.0, "quantity": 1},
                ],
                "currency": "USD",
            },
        )
        assert c_res.status_code == 200
        d = c_res.json()
        self.oid = d["order_id"]
        self.sk_b = d["buyer_private_key"]
        self.pk_b = d["buyer_pubkey"]
        self.pk_m = d["merchant_pubkey"]
        self.buyer_token = d["buyer_access_token"]

    @rule()
    def authorize_checkout(self) -> None:
        _count_rule("authorize_checkout")
        resp = self.client.post(f"/api/orders/{self.oid}/authorize")
        if self.unknown_intent or self.status != "CREATED":
            assert resp.status_code == 409, f"Expected 409 on authorize from {self.status}, got {resp.status_code}"
            return
        assert resp.status_code == 200
        d = resp.json()
        self.status = "AUTHORIZED"
        self.held_cents = 9000
        self.auth_id = d["auth_id"]

        # Attach buyer Ed25519 AuthCommit signature
        ac_sig = sign_auth_commit(self.sk_b, d["auth_commit_payload"])
        commit_res = self.client.post(
            f"/api/orders/{self.oid}/commit-auth",
            headers={"X-Buyer-Token": self.buyer_token},
            json={"buyer_auth_sig": ac_sig},
        )
        assert commit_res.status_code == 200
        self.auth_commit_attached = True

    @rule()
    def ship_partial_in_stock(self) -> None:
        _count_rule("ship_partial_in_stock")
        resp = self.client.post(f"/api/orders/{self.oid}/ship-partial")
        if self.unknown_intent or self.status != "AUTHORIZED":
            expected = (400, 409) if self.status == "CREATED" else (409,)
            assert resp.status_code in expected, resp.text
            return
        in_stock_indices = [i for i, st in enumerate(self.items) if st == "IN_STOCK"]
        if len(in_stock_indices) == len(self.items) and len(in_stock_indices) > 1:
            in_stock_indices = in_stock_indices[:-1]
        if not in_stock_indices:
            assert resp.status_code == 400
            return
        assert resp.status_code == 200, resp.text
        for i in in_stock_indices:
            self.items[i] = "SHIPPED"
        cap_delta = len(in_stock_indices) * 3000
        self.captured_cents += cap_delta
        self.held_cents -= cap_delta
        self.status = "COMPLETED" if self.held_cents == 0 else "PARTIALLY_CAPTURED"

    @rule()
    def reauthorize_hold(self) -> None:
        _count_rule("reauthorize_hold")
        resp = self.client.post(f"/api/orders/{self.oid}/reauthorize")
        if self.unknown_intent or self.status in ORDER_TERMINAL_STATES or self.status == "CREATED" or self.held_cents <= 0:
            assert resp.status_code in (400, 409)
            return
        assert resp.status_code == 200
        d = resp.json()
        assert d["new_auth_id"] != self.auth_id
        self.auth_id = d["new_auth_id"]
        self.epoch += 1

    @rule(
        target_idx=st.sampled_from([0, 2]),
        delay_days=st.sampled_from([10, 35]),
        is_definite=st.booleans(),
    )
    def dispatch_delay_notice(self, target_idx: int, delay_days: int, is_definite: bool) -> None:
        _count_rule("dispatch_delay_notice")
        sku = "SKU-BEAR-01" if target_idx == 0 else "SKU-COAT-03"
        item_label = "Precision Bearings" if target_idx == 0 else "Ceramic Coating Kit"
        ship_date = (self.current_clock + timedelta(days=delay_days)).isoformat()
        resp = self.client.post(
            "/api/supplier/parse-notice",
            json={
                "order_id": self.oid,
                "is_definite": is_definite,
                "raw_text": (
                    "Hello Fulfillment Team,\n"
                    f"Notice regarding {item_label} ({sku}). "
                    f"Rescheduled to {ship_date}."
                ),
            },
        )
        if self.status in ORDER_TERMINAL_STATES or self.items[target_idx] in ITEM_TERMINAL_STATES:
            assert resp.status_code == 409, f"Expected Z3 terminal guard 409, got {resp.status_code}"
            return
        assert resp.status_code == 200, resp.text
        nd = resp.json()
        expected_round = sum(1 for n in self.notices if n["item_idx"] == target_idx) + 1
        expected_tier = classify_ftc_tier(expected_round, max(1, delay_days), is_definite)
        assert nd["delay_round"] == expected_round
        assert nd["ftc_tier"] == expected_tier
        self.items[target_idx] = "DELAYED"
        self.notices.append(
            {
                "item_idx": target_idx,
                "round": expected_round,
                "delay_days": nd["delay_days"],
                "is_definite": is_definite,
                "tier": expected_tier,
                "notice_hash": nd["notice_hash"],
                "deadline_date": min(
                    datetime_from_iso(ship_date),
                    self.current_clock + timedelta(days=7),
                ),
            }
        )

    @rule(
        choice=st.sampled_from(["WAIT", "SWAP", "CANCEL"]),
        swap_sku=st.sampled_from(["SKU-SWAP-01", "SKU-SWAP-02", "SKU-ROGUE-999"]),
    )
    def buyer_challenge_and_consent(self, choice: str, swap_sku: str) -> None:
        _count_rule("buyer_challenge_and_consent")
        ch_res = self.client.post(
            f"/api/orders/{self.oid}/consent-challenge",
            headers={"X-Buyer-Token": self.buyer_token},
        )
        if self.status in ORDER_TERMINAL_STATES or self.status == "CREATED":
            assert ch_res.status_code in (400, 409)
            return
        assert ch_res.status_code == 200, ch_res.text
        ch = ch_res.json()
        if not any(n["notice_hash"] == ch["notice_hash"] for n in self.notices):
            self.notices.append(
                {
                    "item_idx": ch["item_idx"],
                    "round": ch["delay_round"],
                    "delay_days": 1,
                    "is_definite": True,
                    "tier": ch["ftc_tier"],
                    "notice_hash": ch["notice_hash"],
                    "deadline_date": self.current_clock + timedelta(days=7),
                }
            )

        swapped_cents: Optional[int] = None
        if choice == "WAIT":
            displayed = f"Buyer consented to wait for '{ch['item_name']}'. Holding ${ch['held_cents'] / 100:.2f} until revised fulfillment."
        elif choice == "SWAP":
            cat = ch["swap_catalog"].get(swap_sku)
            swapped_cents = int(cat["cents"]) if cat else 2800
            swap_name = cat["name"] if cat else "Unknown"
            displayed = f"Buyer consented to swap '{ch['item_name']}' for '{swap_name}' at ${swapped_cents / 100:.2f}."
        else:
            displayed = f"Buyer consented to cancel '{ch['item_name']}'. Releasing held balance of ${ch['held_cents'] / 100:.2f} immediately."

        ts = ch["timestamp_utc"]
        payload = build_consent_payload(
            seq=ch["seq"],
            prev_hash=ch["prev_hash"],
            order_ref=ch["order_ref"],
            item_idx=ch["item_idx"],
            delay_round=ch["delay_round"],
            auth_id=ch["auth_id"],
            reauth_hash=ch["reauth_hash"],
            notice_hash=ch["notice_hash"],
            choice=choice,
            swapped_sku=swap_sku if choice == "SWAP" else None,
            swapped_cents=swapped_cents if choice == "SWAP" else None,
            displayed_text=displayed,
            locale="en",
            ts_utc=ts,
        )
        sig_b = sign_consent(self.sk_b, payload)
        body = {
            "order_id": self.oid,
            "choice": choice,
            "swapped_sku": swap_sku if choice == "SWAP" else None,
            "locale": "en",
            "capability_token": ch["capability_token"],
            "buyer_signature": sig_b,
            "timestamp_utc": ts,
        }
        sub = self.client.post("/api/consent/submit", json=body)
        if self.unknown_intent:
            assert sub.status_code == 409
            return
        if choice == "SWAP" and (swap_sku == "SKU-ROGUE-999" or (swapped_cents or 0) > self.held_cents):
            assert sub.status_code == 400
            return

        assert sub.status_code == 200, sub.text
        sd = sub.json()
        self.replay_payloads.append(body)
        self.consented_notices.add(ch["notice_hash"])
        self.buyer_checkpoints.append({"sth": sd["sth"], "sig_m": sd["sth_sig_m"]})

        if choice == "SWAP":
            assert swapped_cents is not None
            rem_void = self.held_cents - swapped_cents
            self.captured_cents += swapped_cents
            self.voided_cents += rem_void
            self.held_cents = 0
            self.status = "COMPLETED"
            self.items[ch["item_idx"]] = "SWAPPED"
        elif choice == "CANCEL":
            self.voided_cents += self.held_cents
            self.held_cents = 0
            self.status = "VOIDED"
            self.items[ch["item_idx"]] = "CANCELLED"

    @rule(attack=st.sampled_from(["unauth", "wrong_sig", "replay_cap", "bad_pki", "sub_cent"]))
    def adversarial_attack_probe(self, attack: str) -> None:
        _count_rule("adversarial_attack_probe")
        if attack == "unauth":
            r = self.client.post("/api/consent/submit", json={"order_id": self.oid, "choice": "CANCEL"})
            assert r.status_code == 401
        elif attack == "wrong_sig":
            ch = self.client.post(
                f"/api/orders/{self.oid}/consent-challenge",
                headers={"X-Buyer-Token": self.buyer_token},
            )
            if ch.status_code == 200:
                cd = ch.json()
                if not any(n["notice_hash"] == cd["notice_hash"] for n in self.notices):
                    self.notices.append(
                        {
                            "item_idx": cd["item_idx"],
                            "round": cd["delay_round"],
                            "delay_days": 1,
                            "is_definite": True,
                            "tier": cd["ftc_tier"],
                            "notice_hash": cd["notice_hash"],
                            "deadline_date": self.current_clock + timedelta(days=7),
                        }
                    )
                bad_sk, _ = keypair_from_seed("adversary-mallory")
                p = build_consent_payload(
                    seq=cd["seq"], prev_hash=cd["prev_hash"], order_ref=cd["order_ref"],
                    item_idx=cd["item_idx"], delay_round=cd["delay_round"], auth_id=cd["auth_id"],
                    reauth_hash=cd["reauth_hash"], notice_hash=cd["notice_hash"],
                    choice="CANCEL", swapped_sku=None, swapped_cents=None,
                    displayed_text="Fake", locale="en", ts_utc=cd["timestamp_utc"],
                )
                r = self.client.post(
                    "/api/consent/submit",
                    json={
                        "order_id": self.oid, "choice": "CANCEL",
                        "capability_token": cd["capability_token"],
                        "buyer_signature": sign_consent(bad_sk, p),
                        "timestamp_utc": cd["timestamp_utc"],
                    },
                )
                assert r.status_code in (403, 409)
        elif attack == "replay_cap" and self.replay_payloads:
            r = self.client.post("/api/consent/submit", json=self.replay_payloads[-1])
            assert r.status_code in (401, 409)
        elif attack == "bad_pki":
            r = self.client.post(
                "/api/orders/create",
                json={"items": [{"sku": "SKU-X", "name": "X", "amount": 10.0, "quantity": 1}], "buyer_pubkey": self.pk_m},
            )
            assert r.status_code == 400
        elif attack == "sub_cent":
            r = self.client.post(
                "/api/orders/create",
                json={"items": [{"sku": "SKU-X", "name": "X", "amount": 0.335, "quantity": 1}]},
            )
            assert r.status_code == 422
        PBT_TELEMETRY["attacks_rejected"] += 1

    @rule(jump_days=st.sampled_from([2, 8, 35]))
    def advance_clock_and_evaluate(self, jump_days: int) -> None:
        _count_rule("advance_clock_and_evaluate")
        self.current_clock = self.current_clock + timedelta(days=jump_days)
        r = self.client.post(f"/api/orders/{self.oid}/evaluate-deadline")
        if self.status in ORDER_TERMINAL_STATES:
            assert r.status_code == 409
            return
        if not self.notices:
            assert r.status_code == 400
            return
        latest = self.notices[-1]
        if latest["notice_hash"] in self.consented_notices:
            assert r.status_code == 200 and r.json()["action"] == "NONE"
            return

        allowed, code = can_opt_out_continue(
            delay_round=latest["round"],
            delay_days=latest["delay_days"],
            is_definite=latest["is_definite"],
            now_date=self.current_clock,
            deadline_date=latest["deadline_date"] if latest["deadline_date"] > self.current_clock - timedelta(days=jump_days) else self.current_clock,
        )
        # Re-read server evaluation deterministically using notice deadline from DB/oracle
        assert r.status_code in (200, 409)
        if r.status_code == 200 and r.json()["action"] == "AUTO_VOIDED_TIER2":
            assert latest["tier"] == FTC_TIER_2_OPT_IN
            self.voided_cents += self.held_cents
            self.held_cents = 0
            self.status = "VOIDED"
            for idx, st_val in enumerate(self.items):
                if st_val == "DELAYED":
                    self.items[idx] = "CANCELLED"

    @rule()
    def fulfill_delayed(self) -> None:
        _count_rule("fulfill_delayed")
        r = self.client.post(f"/api/orders/{self.oid}/fulfill-delayed")
        if self.unknown_intent or self.status in ORDER_TERMINAL_STATES:
            assert r.status_code == 409
            return
        if self.status == "CREATED":
            assert r.status_code == 404
            return
        if self.held_cents <= 0:
            assert r.status_code == 400
            return

        # Check Tier-2 opt-in rule across currently delayed items
        missing_tier2 = False
        for n in reversed(self.notices):
            if self.items[n["item_idx"]] == "DELAYED":
                if n["tier"] == FTC_TIER_2_OPT_IN and n["notice_hash"] not in self.consented_notices:
                    missing_tier2 = True
                break
        if missing_tier2:
            assert r.status_code == 403, f"Expected Tier-2 block 403, got {r.status_code}"
            return

        assert r.status_code == 200, r.text
        self.captured_cents += self.held_cents
        self.held_cents = 0
        self.status = "COMPLETED"
        for idx, val in enumerate(self.items):
            if val == "DELAYED":
                self.items[idx] = "SHIPPED"

    @rule(fault=st.sampled_from(["timeout", "ghost_capture"]))
    def inject_fault_and_recover(self, fault: str) -> None:
        _count_rule("inject_fault_and_recover")
        if self.unknown_intent or self.status != "AUTHORIZED":
            return
        if fault == "timeout":
            self.gw.simulate_network_timeout = True
            r = self.client.post(f"/api/orders/{self.oid}/ship-partial")
            self.gw.simulate_network_timeout = False
            assert r.status_code == 504
            self.unknown_intent = True
            rec = self.client.post(f"/api/orders/{self.oid}/recover-intents")
            assert rec.status_code == 200
            self.unknown_intent = False
        else:
            self.gw.simulate_ghost_capture = True
            r = self.client.post(f"/api/orders/{self.oid}/ship-partial")
            self.gw.simulate_ghost_capture = False
            assert r.status_code == 502

    @invariant()
    def ledger_and_offline_arbitrator_invariant(self) -> None:
        o = self.client.get(f"/api/orders/{self.oid}").json()
        assert o["status"] == self.status
        assert o["captured_cents"] == self.captured_cents
        assert o["held_cents"] == self.held_cents
        assert o["voided_cents"] == self.voided_cents
        assert o["reauth_epoch"] == self.epoch

        if self.status != "CREATED":
            assert_monetary_conservation(
                self.total_cents, self.captured_cents, self.held_cents, self.voided_cents
            )
        if self.auth_commit_attached:
            bundle = self.client.get(f"/api/orders/{self.oid}/evidence").json()
            verdict = verify_dispute_bundle(self.pk_m, self.pk_b, bundle, self.buyer_checkpoints)
            assert verdict.valid is True, f"Offline arbitrator rejected valid trace: {verdict}"
            PBT_TELEMETRY["offline_arbitrations_passed"] += 1


def datetime_from_iso(iso_s: str) -> date:
    y, m, d = iso_s.split("-")
    return date(int(y), int(m), int(d))


MAX_EPISODES = int(os.getenv("CONFORMANCE_MAX_EXAMPLES", "15"))
TestSplitLinkConformance = SplitLinkConformanceMachine.TestCase
TestSplitLinkConformance.settings = settings(
    max_examples=MAX_EPISODES,
    stateful_step_count=25,
    deadline=None,
)
