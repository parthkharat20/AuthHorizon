"""
Module 4 Tests: Split-Link Ed25519 Evidence Integrity & Red-Team Chaos Simulator
"""

from fastapi.testclient import TestClient

from backend.gateway.mock_gateway import MockPayPalGateway
from backend.main import app, get_gateway
from backend.protocol.receipts import (
    GENESIS_HASH,
    build_consent_payload,
    compute_chain_digest,
    keypair_from_seed,
    sign_consent,
    verify_consent,
)

app.dependency_overrides[get_gateway] = lambda: MockPayPalGateway()


def _signed_consent(client: TestClient, order_id: int, buyer_token: str, sk_b: str, choice: str = "WAIT"):
    ch = client.post(
        f"/api/orders/{order_id}/consent-challenge",
        headers={"X-Buyer-Token": buyer_token},
    ).json()
    held_dollars = f"{ch['held_cents'] / 100:.2f}"
    displayed = f"Buyer consented to wait for '{ch['item_name']}'. Holding ${held_dollars} until revised fulfillment."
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
        swapped_sku=None,
        swapped_cents=None,
        displayed_text=displayed,
        locale="en",
        ts_utc=ts,
    )
    sig = sign_consent(sk_b, payload)
    return client.post(
        "/api/consent/submit",
        json={
            "order_id": order_id,
            "choice": choice,
            "locale": "en",
            "capability_token": ch["capability_token"],
            "buyer_signature": sig,
            "timestamp_utc": ts,
        },
    )


def test_ed25519_consent_signatures_are_unforgeable():
    """Ed25519 consent signatures verify for authentic buyer key and fail on tamper or wrong key."""
    sk_b, pk_b = keypair_from_seed("m4-buyer")
    _, pk_attacker = keypair_from_seed("m4-attacker")
    payload = build_consent_payload(
        seq=1,
        prev_hash=GENESIS_HASH,
        order_ref="ORD-M4",
        item_idx=0,
        delay_round=1,
        auth_id="AUTH-M4",
        reauth_hash="a" * 64,
        notice_hash="b" * 64,
        choice="SWAP",
        swapped_sku="SKU-SWAP-02",
        swapped_cents=2800,
        displayed_text="Buyer swapped item",
        locale="en",
        ts_utc="2026-12-01T00:00:00Z",
    )
    sig = sign_consent(sk_b, payload)
    assert verify_consent(pk_b, payload, sig) is True
    assert verify_consent(pk_attacker, payload, sig) is False
    assert verify_consent(pk_b, {**payload, "choice": "CANCEL"}, sig) is False

    h1 = compute_chain_digest(GENESIS_HASH, payload, sig)
    h2 = compute_chain_digest(GENESIS_HASH, {**payload, "displayed_text": "tampered"}, sig)
    assert len(h1) == 64 and h1 != h2


def test_chaos_tamper_simulation_endpoint(setup_test_db):
    client = TestClient(app)
    c_res = client.post(
        "/api/orders/create",
        json={
            "items": [
                {"sku": "SKU-BEAR-01", "name": "Bearings", "amount": 30.0, "quantity": 1},
                {"sku": "SKU-PUMP-02", "name": "Pump", "amount": 30.0, "quantity": 1},
            ],
            "currency": "USD",
        },
    ).json()
    order_id = c_res["order_id"]
    client.post(f"/api/orders/{order_id}/authorize")
    client.post(f"/api/orders/{order_id}/ship-partial")

    s_res = _signed_consent(client, order_id, c_res["buyer_access_token"], c_res["buyer_private_key"])
    assert s_res.status_code == 200

    chaos_res = client.post(f"/api/chaos/simulate-tamper/{order_id}")
    assert chaos_res.status_code == 200
    data = chaos_res.json()
    assert data["tamper_detected"] is True
    assert data["ed25519_sig_valid_on_tamper"] is False
    assert "TAMPER DETECTED" in data["verdict"]
    assert data["simulation"] == "CONSENT_TAMPER"


def test_chaos_chain_break_endpoint(setup_test_db):
    client = TestClient(app)
    c_res = client.post(
        "/api/orders/create",
        json={"items": [{"sku": "SKU-BEAR-01", "name": "Bearings", "amount": 30.0, "quantity": 1}], "currency": "USD"},
    ).json()
    order_id = c_res["order_id"]
    client.post(f"/api/orders/{order_id}/authorize")

    assert _signed_consent(client, order_id, c_res["buyer_access_token"], c_res["buyer_private_key"]).status_code == 200
    assert _signed_consent(client, order_id, c_res["buyer_access_token"], c_res["buyer_private_key"]).status_code == 200

    break_res = client.post(f"/api/chaos/simulate-chain-break/{order_id}")
    assert break_res.status_code == 200
    data = break_res.json()
    assert data["chain_break_detected"] is True
    assert "CHAIN BREAK DETECTED" in data["verdict"]
