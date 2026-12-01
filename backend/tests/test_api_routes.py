"""
AuthHorizon FastAPI Route Integration Tests (Split-Link Authenticated Lifecycle)
"""

from datetime import date, timedelta
from fastapi.testclient import TestClient

from backend.gateway.mock_gateway import MockPayPalGateway
from backend.main import app, get_gateway
from backend.protocol.receipts import build_consent_payload, sign_consent

mock_gateway = MockPayPalGateway()
app.dependency_overrides[get_gateway] = lambda: mock_gateway

client = TestClient(app)


def _submit_signed_consent(order_id: int, buyer_token: str, sk_b: str, choice: str, locale: str = "en"):
    ch = client.post(
        f"/api/orders/{order_id}/consent-challenge",
        headers={"X-Buyer-Token": buyer_token},
    )
    assert ch.status_code == 200
    c = ch.json()
    item_name = c["item_name"]
    held_dollars = f"{c['held_cents'] / 100:.2f}"
    displayed_text = (
        f"Buyer consented to wait for '{item_name}'. Holding ${held_dollars} until revised fulfillment."
        if choice == "WAIT"
        else f"Buyer consented to cancel '{item_name}'. Releasing held balance of ${held_dollars} immediately."
    )
    ts = c["timestamp_utc"]
    payload = build_consent_payload(
        seq=c["seq"],
        prev_hash=c["prev_hash"],
        order_ref=c["order_ref"],
        item_idx=c["item_idx"],
        delay_round=c["delay_round"],
        auth_id=c["auth_id"],
        reauth_hash=c["reauth_hash"],
        notice_hash=c["notice_hash"],
        choice=choice,
        swapped_sku=None,
        swapped_cents=None,
        displayed_text=displayed_text,
        locale=locale,
        ts_utc=ts,
    )
    sig = sign_consent(sk_b, payload)
    return client.post(
        "/api/consent/submit",
        json={
            "order_id": order_id,
            "choice": choice,
            "locale": locale,
            "capability_token": c["capability_token"],
            "buyer_signature": sig,
            "timestamp_utc": ts,
        },
    )


def test_api_full_lifecycle():
    res = client.get("/api/health")
    assert res.status_code == 200
    assert res.json()["status"] == "healthy"

    res = client.get("/api/fixtures")
    assert res.status_code == 200
    assert "german" in res.json()

    create_payload = {
        "items": [
            {"sku": "SKU-BEAR-01", "name": "Bearings", "amount": 30.0, "quantity": 1},
            {"sku": "SKU-PUMP-02", "name": "Pump", "amount": 30.0, "quantity": 1},
            {"sku": "SKU-COAT-03", "name": "Coating Kit", "amount": 30.0, "quantity": 1},
        ],
        "currency": "USD",
    }
    res = client.post("/api/orders/create", json=create_payload)
    assert res.status_code == 200
    order_data = res.json()
    order_id = order_data["order_id"]
    buyer_token = order_data["buyer_access_token"]
    sk_b = order_data["buyer_private_key"]
    assert order_data["total_amount"] == 90.0
    assert order_data["total_cents"] == 9000

    res = client.post(f"/api/orders/{order_id}/authorize")
    assert res.status_code == 200
    auth_data = res.json()
    assert auth_data["status"] == "AUTHORIZED"
    assert auth_data["held_amount"] == 90.0

    res = client.post(f"/api/orders/{order_id}/ship-partial")
    assert res.status_code == 200
    ship_data = res.json()
    assert ship_data["status"] == "PARTIALLY_CAPTURED"
    assert ship_data["captured_amount"] == 60.0
    assert ship_data["held_amount"] == 30.0
    assert ship_data["reconciler_verified"] is True

    future_date = (date.today() + timedelta(days=15)).isoformat()
    german_fixture = (
        "Sehr geehrte Damen und Herren,\n"
        f"Lieferengpass bei Platine (SKU-COAT-03). Neuer Termin: {future_date}. Grund: Materialmangel."
    )
    res = client.post("/api/supplier/parse-notice", json={"order_id": order_id, "raw_text": german_fixture})
    assert res.status_code == 200
    assert res.json()["matched_sku"] == "SKU-COAT-03"

    # Unauthenticated consent attempt MUST fail closed
    anon_res = client.post("/api/consent/submit", json={"order_id": order_id, "choice": "WAIT"})
    assert anon_res.status_code == 401

    # Authenticated + Ed25519 signed consent succeeds and returns bilateral STH checkpoint
    res = _submit_signed_consent(order_id, buyer_token, sk_b, "WAIT")
    assert res.status_code == 200
    consent_data = res.json()
    assert consent_data["choice"] == "WAIT"
    assert len(consent_data["consent_hash"]) == 64
    assert consent_data["sth"]["seq"] == 1
    assert consent_data["sth_sig_m"]

    res = client.post(f"/api/orders/{order_id}/fulfill-delayed")
    assert res.status_code == 200
    fulfill_data = res.json()
    assert fulfill_data["status"] == "COMPLETED"
    assert fulfill_data["captured_amount"] == 90.0
    assert fulfill_data["held_amount"] == 0.0

    res = client.get(f"/api/orders/{order_id}")
    assert res.status_code == 200
    details = res.json()
    assert len(details["items"]) == 3
    assert len(details["audits"]) == 2
    assert len(details["consents"]) == 1
