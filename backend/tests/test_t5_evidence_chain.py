"""
AuthHorizon T5 Test Suite — Split-Link Ed25519 Consent Evidence & Chain Integrity
"""

import json
from fastapi.testclient import TestClient

from backend.evidence import generate_order_evidence_bundle, verify_consent_chain
from backend.gateway.mock_gateway import MockPayPalGateway
from backend.main import app, get_gateway
from backend.models import BuyerConsentModel, ConsentChoice
from backend.protocol.merkle import canonical_json
from backend.protocol.receipts import (
    GENESIS_HASH,
    build_consent_payload,
    compute_chain_digest,
    keypair_from_seed,
    sign_consent,
)

_mock_gw = MockPayPalGateway()
app.dependency_overrides[get_gateway] = lambda: _mock_gw


def _make_signed_consent_row(
    *,
    rec_id: int,
    seq: int,
    prev_hash: str,
    choice: ConsentChoice,
    displayed_text: str,
    locale: str,
    sk_b: str,
    pk_b: str,
    ts: str = "2026-11-10T16:00:00Z",
) -> BuyerConsentModel:
    payload = build_consent_payload(
        seq=seq,
        prev_hash=prev_hash,
        order_ref="81R116453E1577428",
        item_idx=0,
        delay_round=1,
        auth_id="4XB76663P4018954X",
        reauth_hash="a" * 64,
        notice_hash="b" * 64,
        choice=choice.value,
        swapped_sku=None,
        swapped_cents=None,
        displayed_text=displayed_text,
        locale=locale,
        ts_utc=ts,
    )
    sig_b = sign_consent(sk_b, payload)
    digest = compute_chain_digest(prev_hash, payload, sig_b)
    return BuyerConsentModel(
        id=rec_id,
        order_id=1,
        seq_num=seq,
        item_idx=0,
        delay_round=1,
        buyer_id=f"ED25519-{pk_b[:12]}",
        buyer_pubkey=pk_b,
        buyer_sig=sig_b,
        auth_id="4XB76663P4018954X",
        reauth_chain_hash="a" * 64,
        notice_hash="b" * 64,
        choice=choice,
        displayed_text=displayed_text,
        locale=locale,
        prev_hash=prev_hash,
        consent_hash=digest,
        canonical_payload=canonical_json(payload),
    )


def test_canonical_json_determinism_and_japanese_utf8_preservation():
    ja_text = "ご注文いただいた商品「Ceramic Coating Kit」の出荷は2026-11-22に延期されました。"
    payload = build_consent_payload(
        seq=1,
        prev_hash=GENESIS_HASH,
        order_ref="81R116453E1577428",
        item_idx=0,
        delay_round=1,
        auth_id="4XB76663P4018954X",
        reauth_hash="a" * 64,
        notice_hash="b" * 64,
        choice="WAIT",
        swapped_sku=None,
        swapped_cents=None,
        displayed_text=ja_text,
        locale="ja",
        ts_utc="2026-11-10T16:00:00Z",
    )
    c1 = canonical_json(payload)
    c2 = canonical_json(payload)
    assert c1 == c2
    assert '":' in c1 and '": ' not in c1
    assert ja_text in c1 and "\\u" not in c1


def test_consent_hash_chain_linkage_and_tamper_checks():
    sk_b, pk_b = keypair_from_seed("t5-buyer-1")
    rec1 = _make_signed_consent_row(
        rec_id=1, seq=1, prev_hash=GENESIS_HASH, choice=ConsentChoice.WAIT,
        displayed_text="Consent 1: Wait", locale="en", sk_b=sk_b, pk_b=pk_b,
    )
    rec2 = _make_signed_consent_row(
        rec_id=2, seq=2, prev_hash=rec1.consent_hash, choice=ConsentChoice.SWAP,
        displayed_text="Consent 2: Swapped", locale="en", sk_b=sk_b, pk_b=pk_b,
    )
    rec3 = _make_signed_consent_row(
        rec_id=3, seq=3, prev_hash=rec2.consent_hash, choice=ConsentChoice.CANCEL,
        displayed_text="Consent 3: Cancelled", locale="en", sk_b=sk_b, pk_b=pk_b,
    )
    ok, err = verify_consent_chain([rec1, rec2, rec3])
    assert ok is True and err is None

    # Column skew (E05) must fail
    rec_skew = _make_signed_consent_row(
        rec_id=4, seq=1, prev_hash=GENESIS_HASH, choice=ConsentChoice.WAIT,
        displayed_text="Wait", locale="en", sk_b=sk_b, pk_b=pk_b,
    )
    rec_skew.choice = ConsentChoice.CANCEL
    ok, err = verify_consent_chain([rec_skew])
    assert ok is False and "Column skew" in (err or "")

    # Broken chain link
    rec2.prev_hash = "f" * 64
    ok, err = verify_consent_chain([rec1, rec2])
    assert ok is False and "Broken chain link" in (err or "")


def _sign_and_submit(client: TestClient, order_id: int, buyer_token: str, sk_b: str, choice: str, locale: str):
    ch = client.post(
        f"/api/orders/{order_id}/consent-challenge",
        headers={"X-Buyer-Token": buyer_token},
    ).json()
    held_dollars = f"{ch['held_cents'] / 100:.2f}"
    displayed = (
        f"Buyer consented to wait for '{ch['item_name']}'. Holding ${held_dollars} until revised fulfillment."
        if choice == "WAIT"
        else f"Buyer consented to cancel '{ch['item_name']}'. Releasing held balance of ${held_dollars} immediately."
    )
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
            "capability_token": ch["capability_token"],
            "buyer_signature": sig,
            "timestamp_utc": ts,
        },
    )


def test_api_evidence_endpoints():
    client = TestClient(app)
    c_res = client.post(
        "/api/orders/create",
        json={
            "items": [
                {"sku": "SKU-BEAR-01", "name": "Bearings", "amount": 30.0, "quantity": 1},
                {"sku": "SKU-COAT-03", "name": "Coating Kit", "amount": 30.0, "quantity": 1},
            ],
            "currency": "USD",
        },
    ).json()
    order_id = c_res["order_id"]
    client.post(f"/api/orders/{order_id}/authorize")
    client.post(f"/api/orders/{order_id}/ship-partial")

    consent_res = _sign_and_submit(client, order_id, c_res["buyer_access_token"], c_res["buyer_private_key"], "WAIT", "ja")
    assert consent_res.status_code == 200
    c_data = consent_res.json()
    assert "consent_hash" in c_data and "prev_hash" in c_data and "sth" in c_data

    ev_res = client.get(f"/api/orders/{order_id}/evidence")
    assert ev_res.status_code == 200
    bundle = ev_res.json()
    assert len(bundle["evidence_bundle_sha256"]) == 64
    assert bundle["cryptographic_verification"]["chain_valid"] is True
    assert bundle["consent_records"][-1]["locale"] == "ja"

    dl_res = client.get(f"/api/orders/{order_id}/evidence/download")
    assert dl_res.status_code == 200
    assert json.loads(dl_res.text)["evidence_bundle_sha256"] == bundle["evidence_bundle_sha256"]

    v_res = client.post(f"/api/orders/{order_id}/evidence/verify")
    assert v_res.status_code == 200
    v_data = v_res.json()
    assert v_data["chain_valid"] is True and v_data["audit_status"] == "VERIFIED_TAMPER_EVIDENT"
    assert v_data["is_tamper_free"] is True and v_data["paypal_synced"] is True


def test_cross_order_consent_chain_isolation():
    client = TestClient(app)
    res_a = client.post(
        "/api/orders/create",
        json={"items": [{"sku": "SKU-A", "name": "Item A", "amount": 25.0, "quantity": 1}], "currency": "USD"},
    ).json()
    order_a_id = res_a["order_id"]
    client.post(f"/api/orders/{order_a_id}/authorize")
    consent_a = _sign_and_submit(client, order_a_id, res_a["buyer_access_token"], res_a["buyer_private_key"], "WAIT", "en").json()
    assert consent_a["prev_hash"] == GENESIS_HASH

    res_b = client.post(
        "/api/orders/create",
        json={"items": [{"sku": "SKU-B", "name": "Item B", "amount": 40.0, "quantity": 1}], "currency": "USD"},
    ).json()
    order_b_id = res_b["order_id"]
    client.post(f"/api/orders/{order_b_id}/authorize")
    consent_b = _sign_and_submit(client, order_b_id, res_b["buyer_access_token"], res_b["buyer_private_key"], "CANCEL", "en").json()
    assert consent_b["prev_hash"] == GENESIS_HASH
    assert consent_b["prev_hash"] != consent_a["consent_hash"]
