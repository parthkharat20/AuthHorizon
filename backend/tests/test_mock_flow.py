"""
AuthHorizon Core Test Suite (Trace-Calibrated Mock Gateway, /reauthorize, & Safety Gate)
"""

from datetime import date, timedelta
import pytest

from backend.ai.validator import evaluate_review_routing, match_item_in_order, sanitize_and_validate_extraction
from backend.gateway.mock_gateway import MockPayPalGateway
from backend.models import AIExtractionResult, Confidence, compute_consent_hash
from backend.reconciler import PaymentReconciler


def test_full_mock_split_capture_lifecycle():
    """Verify $90 order -> $60 partial capture -> $30 final capture using trace-calibrated PayPal schema."""
    gateway = MockPayPalGateway()
    reconciler = PaymentReconciler(gateway)

    items = [
        {"name": "Bearings", "sku": "SKU-BEAR-01", "unit_amount": 30.0, "quantity": 1},
        {"name": "Pump", "sku": "SKU-PUMP-02", "unit_amount": 30.0, "quantity": 1},
        {"name": "Coating Kit", "sku": "SKU-COAT-03", "unit_amount": 30.0, "quantity": 1},
    ]
    order = gateway.create_order(items=items, total_amount=90.0, request_id="REQ-001")
    assert order["status"] == "CREATED"

    auth = gateway.authorize_order(order["id"], request_id="REQ-002")
    auth_id = auth["id"]
    # Real PayPal REST v2 trace omits remaining_amount
    assert "remaining_amount" not in auth
    assert auth["amount"]["value"] == "90.00"

    cap1 = gateway.capture_authorization(
        auth_id=auth_id,
        amount=60.0,
        final_capture=False,
        request_id="REQ-003",
        note="Shipped items 1 and 2",
    )
    assert cap1["status"] == "COMPLETED"
    assert cap1["amount"]["value"] == "60.00"

    ok, msg, live_auth = reconciler.reconcile_authorization(
        auth_id, "PARTIALLY_CAPTURED", 30.0, expected_capture_ids=[cap1["id"]]
    )
    assert ok is True, msg
    assert live_auth["status"] == "PARTIALLY_CAPTURED"
    assert gateway.get_authorized_capture_sum_cents(auth_id) == 6000

    cap2 = gateway.capture_authorization(
        auth_id=auth_id,
        amount=30.0,
        final_capture=True,
        request_id="REQ-004",
        note="Shipped delayed item",
    )
    assert cap2["status"] == "COMPLETED"
    assert cap2["final_capture"] is True

    ok, msg, live_auth = reconciler.reconcile_authorization(
        auth_id, "CAPTURED", 0.0, expected_capture_ids=[cap1["id"], cap2["id"]]
    )
    assert ok is True, msg
    assert gateway.get_authorized_capture_sum_cents(auth_id) == 9000


def test_reauthorize_retires_old_handle_monotonically():
    """Verify /reauthorize mints auth1 != auth0 and blocks subsequent captures on retired auth0."""
    gateway = MockPayPalGateway()
    order = gateway.create_order(items=[], total_amount=90.0, request_id="REQ-REAUTH-ORD")
    auth0 = gateway.authorize_order(order["id"], request_id="REQ-REAUTH-0")["id"]
    gateway.capture_authorization(auth0, 60.0, False, "REQ-REAUTH-CAP0")

    auth1_obj = gateway.reauthorize_authorization(auth0, 30.0, "REQ-REAUTH-1")
    auth1 = auth1_obj["id"]
    assert auth1 != auth0
    assert auth1_obj["amount"]["value"] == "30.00"
    assert gateway.get_authorization(auth0)["status"] == "EXPIRED"

    with pytest.raises(ValueError, match="Cannot capture on EXPIRED"):
        gateway.capture_authorization(auth0, 30.0, True, "REQ-REAUTH-OLD-REPLAY")

    cap_new = gateway.capture_authorization(auth1, 30.0, True, "REQ-REAUTH-CAP1")
    assert cap_new["status"] == "COMPLETED"


def test_cancel_void_lifecycle():
    gateway = MockPayPalGateway()
    reconciler = PaymentReconciler(gateway)

    order = gateway.create_order(items=[], total_amount=90.0, request_id="REQ-101")
    auth_id = gateway.authorize_order(order["id"], request_id="REQ-102")["id"]
    cap1 = gateway.capture_authorization(auth_id=auth_id, amount=60.0, final_capture=False, request_id="REQ-103")

    void_res = gateway.void_authorization(auth_id)
    assert void_res["status"] == "VOIDED"

    ok, msg, _ = reconciler.reconcile_authorization(auth_id, "VOIDED", 0.0, expected_capture_ids=[cap1["id"]])
    assert ok is True, msg


def test_reconciler_catches_ghost_capture():
    gateway = MockPayPalGateway()
    gateway.simulate_ghost_capture = True
    reconciler = PaymentReconciler(gateway)

    order = gateway.create_order(items=[], total_amount=90.0, request_id="REQ-201")
    auth_id = gateway.authorize_order(order["id"], request_id="REQ-202")["id"]
    gateway.capture_authorization(auth_id=auth_id, amount=60.0, final_capture=False, request_id="REQ-203")

    ok, msg, _ = reconciler.reconcile_authorization(auth_id, "PARTIALLY_CAPTURED", 30.0)
    assert ok is False
    assert "Status mismatch" in msg


def test_financial_safety_gate_rejects_currency_symbols():
    future_date = (date.today() + timedelta(days=15)).isoformat()
    dirty_extractions = [
        {"item_identifier": "Coating $30", "new_ship_date": future_date, "reason": "Late", "language": "en", "confidence_item": "HIGH", "confidence_date": "HIGH", "confidence_reason": "HIGH"},
        {"item_identifier": "Coating", "new_ship_date": future_date, "reason": "Price is 30.00 USD", "language": "en", "confidence_item": "HIGH", "confidence_date": "HIGH", "confidence_reason": "HIGH"},
        {"item_identifier": "Coating", "new_ship_date": future_date, "reason": "Refund 25€ to user", "language": "en", "confidence_item": "HIGH", "confidence_date": "HIGH", "confidence_reason": "HIGH"},
    ]
    for item in dirty_extractions:
        with pytest.raises(ValueError) as exc:
            sanitize_and_validate_extraction(item)
        msg = str(exc.value).lower()
        assert "currency" in msg or "digit" in msg


def test_item_fuzzy_matching_and_review_routing():
    future_date = (date.today() + timedelta(days=15)).isoformat()
    order_items = [{"sku": "SKU-COAT-03", "name": "Ceramic Coating Kit Industrial", "unit_amount": 30.0}]

    matched, _ = match_item_in_order("SKU-COAT-03", order_items)
    assert matched is not None and matched["sku"] == "SKU-COAT-03"

    matched, _ = match_item_in_order("Ceramic Coating", order_items)
    assert matched is not None and matched["sku"] == "SKU-COAT-03"

    clean_ext = AIExtractionResult(
        item_identifier="Ceramic Coating",
        new_ship_date=future_date,
        reason="Supply chain delay",
        language="en",
        confidence_item=Confidence.HIGH,
        confidence_date=Confidence.HIGH,
        confidence_reason=Confidence.HIGH,
    )
    needs_review, _ = evaluate_review_routing(clean_ext, matched)
    assert needs_review is False

    low_conf_ext = AIExtractionResult(
        item_identifier="Ceramic Coating",
        new_ship_date=future_date,
        reason="Delay",
        language="en",
        confidence_item=Confidence.HIGH,
        confidence_date=Confidence.LOW,
        confidence_reason=Confidence.HIGH,
    )
    needs_review, msg = evaluate_review_routing(low_conf_ext, matched)
    assert needs_review is True and "Low or Medium" in msg


def test_tamper_evident_consent_hash():
    text = "We will hold $30.00 until Nov 20, 2026."
    h1 = compute_consent_hash(text, "WAIT", "2026-11-10T12:00:00Z")
    h2 = compute_consent_hash(text, "WAIT", "2026-11-10T12:00:00Z")
    h3 = compute_consent_hash(text + " ", "WAIT", "2026-11-10T12:00:00Z")
    assert h1 == h2 and len(h1) == 64 and h1 != h3
