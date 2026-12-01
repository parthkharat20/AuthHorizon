"""
AuthHorizon Post-Action Reconciler
Independent minor-unit balance & state verifier.
Reconciles gross authorization hold minus SUM(captures) without trusting
client-side math or synthetic gateway remaining_amount fields.
"""

from typing import Any, Dict, Iterable, Optional, Tuple

from backend.gateway.base import PayPalGatewayInterface
from backend.protocol.money import cents_to_dollars, to_cents


class PaymentReconciler:
    def __init__(self, gateway: PayPalGatewayInterface) -> None:
        self.gateway = gateway

    def reconcile_authorization(
        self,
        auth_id: str,
        expected_status: str,
        expected_remaining: float,
        expected_capture_ids: Optional[Iterable[str]] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Verify live gateway authorization status AND exact remaining balance in integer cents."""
        try:
            expected_rem_cents = to_cents(expected_remaining)
        except ValueError as exc:
            return False, f"Invalid expected_remaining precision: {exc}", {}

        try:
            live_auth = self.gateway.get_authorization(auth_id)
        except Exception as exc:
            return False, f"Reconciler GET call failed: {exc}", {}

        live_status = live_auth.get("status")
        if live_status != expected_status:
            return (
                False,
                f"Status mismatch: live PayPal status is '{live_status}', expected '{expected_status}'",
                live_auth,
            )

        # Compute live captured / remaining cents from gross hold - SUM(settled captures)
        amount_obj = live_auth.get("amount") or {}
        if "value" in amount_obj:
            try:
                gross_cents = to_cents(amount_obj["value"])
            except ValueError as exc:
                return False, f"Invalid gateway gross amount: {exc}", live_auth
        else:
            gross_cents = None

        captured_cents: Optional[int] = None
        if expected_capture_ids is not None and gross_cents is not None:
            try:
                captured_cents = sum(
                    to_cents(self.gateway.get_capture(cid)["amount"]["value"])
                    for cid in expected_capture_ids
                    if self.gateway.get_capture(cid).get("status") == "COMPLETED"
                )
            except Exception as exc:
                return False, f"Reconciler GET capture sum failed: {exc}", live_auth
        elif hasattr(self.gateway, "get_authorized_capture_sum_cents") and gross_cents is not None:
            captured_cents = int(self.gateway.get_authorized_capture_sum_cents(auth_id))

        if live_status == "VOIDED":
            live_remaining_cents = 0
        elif live_status == "CAPTURED":
            # PayPal final_capture=true releases any uncaptured swap differential (remaining hold becomes 0).
            if gross_cents is not None and captured_cents is not None:
                if captured_cents <= 0 or captured_cents > gross_cents:
                    return (
                        False,
                        f"Captured sum {captured_cents}c out of bounds for gross hold {gross_cents}c",
                        live_auth,
                    )
            live_remaining_cents = 0
        elif captured_cents is not None and gross_cents is not None:
            live_remaining_cents = gross_cents - captured_cents
        elif "remaining_amount" in live_auth:
            live_remaining_cents = to_cents(live_auth["remaining_amount"])
        else:
            return (
                False,
                "Cannot verify remaining balance: gateway omitted remaining_amount and no capture list supplied",
                live_auth,
            )

        if live_remaining_cents != expected_rem_cents:
            return (
                False,
                f"Remaining balance mismatch: live is {cents_to_dollars(live_remaining_cents):.2f} "
                f"({live_remaining_cents}c), expected {cents_to_dollars(expected_rem_cents):.2f} ({expected_rem_cents}c)",
                live_auth,
            )

        return True, "Authorization reconciled successfully", live_auth

    def reconcile_capture(
        self,
        capture_id: str,
        expected_amount: float,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Verify live PayPal capture object exists and settled exact integer cents (0c tolerance)."""
        try:
            expected_cents = to_cents(expected_amount, allow_zero=False)
        except ValueError as exc:
            return False, f"Invalid expected capture amount precision: {exc}", {}

        try:
            live_cap = self.gateway.get_capture(capture_id)
        except Exception as exc:
            return False, f"Reconciler GET capture failed: {exc}", {}

        live_status = live_cap.get("status")
        if live_status != "COMPLETED":
            return (
                False,
                f"Capture status is '{live_status}', expected 'COMPLETED'",
                live_cap,
            )

        try:
            live_cents = to_cents(live_cap.get("amount", {}).get("value", "0.00"))
        except ValueError as exc:
            return False, f"Invalid live capture amount format: {exc}", live_cap

        if live_cents != expected_cents:
            return (
                False,
                f"Captured amount mismatch: live is {cents_to_dollars(live_cents):.2f} ({live_cents}c), "
                f"expected {cents_to_dollars(expected_cents):.2f} ({expected_cents}c)",
                live_cap,
            )

        return True, "Capture reconciled successfully", live_cap
