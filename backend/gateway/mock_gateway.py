"""
AuthHorizon Trace-Calibrated Deterministic Mock PayPal Gateway

Matches real PayPal REST v2 Sandbox semantics (`evidence/paypal-sandbox-run.json`):
- Integer minor-unit (`cents`) internal accounting.
- `get_authorization` returns gross `amount`, `status`, and `expiration_time` without
  emitting synthetic `remaining_amount` cheat fields.
- Supports `/reauthorize` handle rotation (`auth_r != auth_{r-1}`) while monotonically
  retiring prior handles against future captures/voids.
- Simulates realistic network timeouts, ghost captures, void rejections, and payload conflicts.
"""

from datetime import datetime, timedelta, timezone
import threading
import time
from typing import Any, Dict, List
import uuid

from backend.gateway.base import PayPalGatewayInterface
from backend.protocol.merkle import canonical_json
from backend.protocol.money import format_cents, to_cents


class MockPayPalGateway(PayPalGatewayInterface):
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.authorizations: Dict[str, Dict[str, Any]] = {}
        self.captures: Dict[str, Dict[str, Any]] = {}
        self._auth_ledger: Dict[str, Dict[str, Any]] = {}
        self._idempotency_payloads: Dict[str, str] = {}

        # Test simulation flags
        self.simulate_network_timeout: bool = False
        self.simulate_ghost_capture: bool = False
        self.simulate_void_rejection: bool = False
        self.simulated_rtt_seconds: float = 0.0

    def _sleep_rtt(self) -> None:
        if self.simulated_rtt_seconds > 0.0:
            time.sleep(self.simulated_rtt_seconds)

    def _record_idempotency_check(self, request_id: str, action: str, payload: Dict[str, Any]) -> None:
        sig = canonical_json({"action": action, "payload": payload})
        prev = self._idempotency_payloads.get(request_id)
        if prev is not None and prev != sig:
            raise ValueError(f"IDEMPOTENCY_CONFLICT: PayPal-Request-Id '{request_id}' reused with distinct payload")
        self._idempotency_payloads[request_id] = sig

    def create_order(self, items: List[Dict[str, Any]], total_amount: float, request_id: str) -> Dict[str, Any]:
        self._sleep_rtt()
        if self.simulate_network_timeout:
            raise TimeoutError("Simulated PayPal gateway timeout on create_order")

        with self._lock:
            total_cents = to_cents(total_amount, allow_zero=False)
            self._record_idempotency_check(request_id, "CREATE_ORDER", {"total_cents": total_cents, "items": items})

            for existing_ord in self.orders.values():
                if existing_ord.get("request_id") == request_id:
                    return existing_ord

            order_id = f"MOCK-ORD-{uuid.uuid4().hex[:12].upper()}"
            order_obj = {
                "id": order_id,
                "status": "CREATED",
                "intent": "AUTHORIZE",
                "total_cents": total_cents,
                "items": items,
                "request_id": request_id,
                "links": [
                    {
                        "rel": "approve",
                        "href": f"https://www.sandbox.paypal.com/checkoutnow?token={order_id}",
                    }
                ],
                "created_at": time.time(),
            }
            self.orders[order_id] = order_obj
            return order_obj

    def authorize_order(self, paypal_order_id: str, request_id: str) -> Dict[str, Any]:
        self._sleep_rtt()
        if self.simulate_network_timeout:
            raise TimeoutError("Simulated PayPal gateway timeout on authorize_order")

        with self._lock:
            self._record_idempotency_check(request_id, "AUTHORIZE", {"order_id": paypal_order_id})
            for existing_auth in self.authorizations.values():
                if existing_auth.get("request_id") == request_id:
                    return existing_auth

            order = self.orders.get(paypal_order_id)
            if not order:
                raise ValueError(f"Order {paypal_order_id} not found")

            now = datetime.now(timezone.utc)
            gross_cents = int(order["total_cents"])
            auth_id = f"MOCK-AUTH-{uuid.uuid4().hex[:12].upper()}"
            auth_obj = {
                "id": auth_id,
                "status": "CREATED",
                "order_id": paypal_order_id,
                "amount": {
                    "currency_code": "USD",
                    "value": format_cents(gross_cents),
                },
                "create_time": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "update_time": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "expiration_time": (now + timedelta(days=29)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "request_id": request_id,
                "links": [
                    {"rel": "self", "href": f"https://api-m.sandbox.paypal.com/v2/payments/authorizations/{auth_id}", "method": "GET"},
                    {"rel": "capture", "href": f"https://api-m.sandbox.paypal.com/v2/payments/authorizations/{auth_id}/capture", "method": "POST"},
                    {"rel": "void", "href": f"https://api-m.sandbox.paypal.com/v2/payments/authorizations/{auth_id}/void", "method": "POST"},
                    {"rel": "reauthorize", "href": f"https://api-m.sandbox.paypal.com/v2/payments/authorizations/{auth_id}/reauthorize", "method": "POST"},
                ],
            }
            self.authorizations[auth_id] = auth_obj
            self._auth_ledger[auth_id] = {
                "gross_cents": gross_cents,
                "captured_cents": 0,
                "remaining_cents": gross_cents,
                "capture_ids": [],
                "retired": False,
            }
            order["status"] = "COMPLETED"
            order["auth_id"] = auth_id
            return auth_obj

    def capture_authorization(
        self,
        auth_id: str,
        amount: float,
        final_capture: bool,
        request_id: str,
        note: str = "",
    ) -> Dict[str, Any]:
        self._sleep_rtt()
        if self.simulate_network_timeout:
            raise TimeoutError("Simulated PayPal gateway timeout on capture_authorization")

        with self._lock:
            cap_cents = to_cents(amount, allow_zero=False)
            self._record_idempotency_check(
                request_id,
                "CAPTURE",
                {"auth_id": auth_id, "cap_cents": cap_cents, "final_capture": final_capture},
            )

            for existing_cap in self.captures.values():
                if existing_cap.get("request_id") == request_id:
                    return existing_cap

            auth = self.authorizations.get(auth_id)
            ledger = self._auth_ledger.get(auth_id)
            if not auth or not ledger:
                raise ValueError(f"Authorization {auth_id} not found")

            if ledger.get("retired") or auth["status"] in ("VOIDED", "EXPIRED", "CAPTURED"):
                raise ValueError(f"Cannot capture on {auth['status']} authorization (retired={ledger.get('retired')})")

            if cap_cents > ledger["remaining_cents"]:
                raise ValueError(
                    f"Capture amount {cap_cents}c exceeds remaining {ledger['remaining_cents']}c"
                )

            capture_id = f"MOCK-CAP-{uuid.uuid4().hex[:12].upper()}"
            cap_obj = {
                "id": capture_id,
                "status": "COMPLETED",
                "amount": {"currency_code": "USD", "value": format_cents(cap_cents)},
                "final_capture": final_capture,
                "auth_id": auth_id,
                "request_id": request_id,
                "note_to_payer": note,
                "created_at": time.time(),
            }
            self.captures[capture_id] = cap_obj

            # Ghost capture simulation: returns 200 payload but does not record against internal auth ledger
            if not self.simulate_ghost_capture:
                ledger["remaining_cents"] -= cap_cents
                ledger["captured_cents"] += cap_cents
                ledger["capture_ids"].append(capture_id)
                if final_capture or ledger["remaining_cents"] == 0:
                    auth["status"] = "CAPTURED"
                else:
                    auth["status"] = "PARTIALLY_CAPTURED"
                auth["update_time"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            return cap_obj

    def reauthorize_authorization(self, auth_id: str, amount: float, request_id: str) -> Dict[str, Any]:
        """Mint a fresh authorization handle for remaining funds and monotonically retire old handle."""
        self._sleep_rtt()
        if self.simulate_network_timeout:
            raise TimeoutError("Simulated PayPal gateway timeout on reauthorize_authorization")

        with self._lock:
            req_cents = to_cents(amount, allow_zero=False)
            self._record_idempotency_check(request_id, "REAUTHORIZE", {"auth_id": auth_id, "req_cents": req_cents})

            for existing_auth in self.authorizations.values():
                if existing_auth.get("request_id") == request_id:
                    return existing_auth

            old_auth = self.authorizations.get(auth_id)
            old_ledger = self._auth_ledger.get(auth_id)
            if not old_auth or not old_ledger:
                raise ValueError(f"Authorization {auth_id} not found")
            if old_ledger.get("retired") or old_auth["status"] in ("VOIDED", "EXPIRED", "CAPTURED"):
                raise ValueError(f"Cannot reauthorize handle in state {old_auth['status']}")
            if req_cents != old_ledger["remaining_cents"]:
                raise ValueError(
                    f"Reauthorization amount {req_cents}c must match remaining hold {old_ledger['remaining_cents']}c"
                )

            old_ledger["retired"] = True
            old_auth["status"] = "EXPIRED"

            now = datetime.now(timezone.utc)
            new_auth_id = f"MOCK-AUTH-{uuid.uuid4().hex[:12].upper()}"
            new_auth = {
                "id": new_auth_id,
                "status": "CREATED",
                "order_id": old_auth["order_id"],
                "parent_auth_id": auth_id,
                "amount": {"currency_code": "USD", "value": format_cents(req_cents)},
                "create_time": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "update_time": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "expiration_time": (now + timedelta(days=29)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "request_id": request_id,
                "links": [
                    {"rel": "self", "href": f"https://api-m.sandbox.paypal.com/v2/payments/authorizations/{new_auth_id}", "method": "GET"},
                    {"rel": "capture", "href": f"https://api-m.sandbox.paypal.com/v2/payments/authorizations/{new_auth_id}/capture", "method": "POST"},
                    {"rel": "void", "href": f"https://api-m.sandbox.paypal.com/v2/payments/authorizations/{new_auth_id}/void", "method": "POST"},
                ],
            }
            self.authorizations[new_auth_id] = new_auth
            self._auth_ledger[new_auth_id] = {
                "gross_cents": req_cents,
                "captured_cents": 0,
                "remaining_cents": req_cents,
                "capture_ids": [],
                "retired": False,
            }
            return new_auth

    def void_authorization(self, auth_id: str) -> Dict[str, Any]:
        self._sleep_rtt()
        if self.simulate_void_rejection:
            raise ValueError("AUTHORIZATION_CANNOT_BE_VOIDED: Simulated void rejection")

        with self._lock:
            auth = self.authorizations.get(auth_id)
            ledger = self._auth_ledger.get(auth_id)
            if not auth or not ledger:
                raise ValueError(f"Authorization {auth_id} not found")
            if ledger.get("retired") or auth["status"] in ("VOIDED", "EXPIRED", "CAPTURED"):
                raise ValueError(f"Cannot void authorization in state {auth['status']}")

            auth["status"] = "VOIDED"
            ledger["remaining_cents"] = 0
            auth["update_time"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return {"id": auth_id, "status": "VOIDED"}

    def get_authorization(self, auth_id: str) -> Dict[str, Any]:
        """Return PayPal REST v2 authorization view without synthetic remaining_amount."""
        with self._lock:
            auth = self.authorizations.get(auth_id)
            if not auth:
                raise ValueError(f"Authorization {auth_id} not found")
            return dict(auth)

    def get_authorized_capture_sum_cents(self, auth_id: str) -> int:
        """Compute authoritative minor-unit sum of completed captures recorded under `auth_id`."""
        with self._lock:
            ledger = self._auth_ledger.get(auth_id)
            if not ledger:
                raise ValueError(f"Authorization {auth_id} not found")
            return sum(
                to_cents(self.captures[cid]["amount"]["value"])
                for cid in ledger["capture_ids"]
                if self.captures.get(cid, {}).get("status") == "COMPLETED"
            )

    def get_capture(self, capture_id: str) -> Dict[str, Any]:
        with self._lock:
            cap = self.captures.get(capture_id)
            if not cap:
                raise ValueError(f"Capture {capture_id} not found")
            return dict(cap)

    def verify_webhook_signature(self, headers: Dict[str, str], raw_body: str, webhook_id: str) -> bool:
        return headers.get("paypal-transmission-sig") != "INVALID"
