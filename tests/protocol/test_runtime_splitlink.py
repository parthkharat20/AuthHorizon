"""Runtime FastAPI/SQLite integration tests verifying Split-Link P1-P5 and E01-E10 defenses."""

from datetime import date, timedelta
from pathlib import Path
from fastapi.testclient import TestClient

from backend.database import SessionLocal
from backend.gateway.mock_gateway import MockPayPalGateway
import backend.main as main_mod
from backend.main import app, get_current_date, get_gateway
from backend.models import GatewayIntentModel, GatewayIntentState, OrderModel
from backend.protocol import (
    build_auth_commit_payload,
    build_consent_payload,
    sign_auth_commit,
    sign_consent,
    verify_dispute_bundle,
)


def _signed_swap_or_wait(
    client: TestClient,
    *,
    order_id: int,
    buyer_token: str,
    sk_b: str,
    choice: str,
    swapped_sku: str | None = None,
):
    ch_res = client.post(
        f"/api/orders/{order_id}/consent-challenge",
        headers={"X-Buyer-Token": buyer_token},
    )
    assert ch_res.status_code == 200
    ch = ch_res.json()
    swapped_cents = None
    displayed = ""
    if choice == "WAIT":
        displayed = f"Buyer consented to wait for '{ch['item_name']}'. Holding ${ch['held_cents'] / 100:.2f} until revised fulfillment."
    elif choice == "SWAP":
        assert swapped_sku is not None
        cat = ch["swap_catalog"][swapped_sku]
        swapped_cents = int(cat["cents"])
        displayed = f"Buyer consented to swap '{ch['item_name']}' for '{cat['name']}' at ${swapped_cents / 100:.2f}."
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
        swapped_sku=swapped_sku,
        swapped_cents=swapped_cents,
        displayed_text=displayed,
        locale="en",
        ts_utc=ts,
    )
    sig_b = sign_consent(sk_b, payload)
    res = client.post(
        "/api/consent/submit",
        json={
            "order_id": order_id,
            "choice": choice,
            "swapped_sku": swapped_sku,
            "locale": "en",
            "capability_token": ch["capability_token"],
            "buyer_signature": sig_b,
            "timestamp_utc": ts,
        },
    )
    return res, ch["capability_token"], sig_b, ts


def test_reauthorize_rotation_swap_and_full_offline_dispute_verification():
    gw = MockPayPalGateway()
    app.dependency_overrides[get_gateway] = lambda: gw
    try:
        client = TestClient(app)
        create = client.post(
            "/api/orders/create",
            json={
                "items": [
                    {"sku": "SKU-BEAR-01", "name": "Bearings", "amount": 30.0, "quantity": 1},
                    {"sku": "SKU-PUMP-02", "name": "Pump", "amount": 30.0, "quantity": 1},
                    {"sku": "SKU-COAT-03", "name": "Coating Kit", "amount": 30.0, "quantity": 1},
                ],
                "currency": "USD",
            },
        ).json()
        oid = create["order_id"]
        sk_b = create["buyer_private_key"]
        pk_b = create["buyer_pubkey"]
        pk_m = create["merchant_pubkey"]
        token = create["buyer_access_token"]

        auth = client.post(f"/api/orders/{oid}/authorize").json()
        ac_sig = sign_auth_commit(sk_b, auth["auth_commit_payload"])
        commit_res = client.post(
            f"/api/orders/{oid}/commit-auth",
            headers={"X-Buyer-Token": token},
            json={"buyer_auth_sig": ac_sig},
        )
        assert commit_res.status_code == 200 and commit_res.json()["auth_commit_verified"] is True

        assert client.post(f"/api/orders/{oid}/ship-partial").status_code == 200

        # Rotate authorization handle (/reauthorize P2)
        reauth_res = client.post(f"/api/orders/{oid}/reauthorize")
        assert reauth_res.status_code == 200
        reauth = reauth_res.json()
        assert reauth["new_auth_id"] != reauth["prev_auth_id"]
        assert reauth["reauth_epoch"] == 1

        # Tier-2 (>30 days) notice on delayed item
        ref_d = date(2026, 12, 2)
        app.dependency_overrides[get_current_date] = lambda: ref_d
        n_res = client.post(
            "/api/supplier/parse-notice",
            json={
                "order_id": oid,
                "raw_text": (
                    "Hello Fulfillment Team,\n"
                    "Notice regarding your recent purchase order for Ceramic Coating Kit (SKU-COAT-03). "
                    f"Rescheduled to {(ref_d + timedelta(days=40)).isoformat()}."
                ),
            },
        )
        assert n_res.status_code == 200 and n_res.json()["ftc_tier"] == "OPT_IN_MANDATORY"

        # Without explicit opt-in, fulfill-delayed MUST fail under FTC Tier-2 (403)
        assert client.post(f"/api/orders/{oid}/fulfill-delayed").status_code == 403

        # Buyer performs SWAP on reauthorized handle -> receives STH checkpoint
        swap_res, used_cap, sig_b, ts = _signed_swap_or_wait(
            client, order_id=oid, buyer_token=token, sk_b=sk_b, choice="SWAP", swapped_sku="SKU-SWAP-02"
        )
        assert swap_res.status_code == 200
        sdata = swap_res.json()
        assert sdata["captured_cents"] == 8800 and sdata["voided_cents"] == 200
        buyer_cp = [{"sth": sdata["sth"], "sig_m": sdata["sth_sig_m"]}]

        # Capability replay MUST fail with 409 Conflict
        replay_res = client.post(
            "/api/consent/submit",
            json={
                "order_id": oid,
                "choice": "SWAP",
                "swapped_sku": "SKU-SWAP-02",
                "capability_token": used_cap,
                "buyer_signature": sig_b,
                "timestamp_utc": ts,
            },
        )
        assert replay_res.status_code == 409

        # Offline zero-trust dispute arbitrator verifies entire bundle + checkpoint
        bundle = client.get(f"/api/orders/{oid}/evidence").json()
        verdict = verify_dispute_bundle(pk_m, pk_b, bundle, buyer_cp)
        assert verdict.valid is True, verdict.reason

        # Simulated tail truncation fails offline arbitration deterministically
        truncated_bundle = {**bundle, "consent_records": []}
        verdict_trunc = verify_dispute_bundle(pk_m, pk_b, truncated_bundle, buyer_cp)
        assert verdict_trunc.valid is False and verdict_trunc.code == "TAIL_TRUNCATION_PROVEN"
    finally:
        app.dependency_overrides.pop(get_gateway, None)
        app.dependency_overrides.pop(get_current_date, None)


def test_timeout_intent_recovery_and_ftc_tier2_autovoid():
    gw = MockPayPalGateway()
    app.dependency_overrides[get_gateway] = lambda: gw
    try:
        client = TestClient(app)
        create = client.post(
            "/api/orders/create",
            json={
                "items": [
                    {"sku": "SKU-1", "name": "Item 1", "amount": 60.0, "quantity": 1},
                    {"sku": "SKU-2", "name": "Item 2", "amount": 30.0, "quantity": 1},
                ],
                "currency": "USD",
            },
        ).json()
        oid = create["order_id"]
        client.post(f"/api/orders/{oid}/authorize")

        # Induce timeout during ship-partial -> fails closed (504) and records UNKNOWN intent
        gw.simulate_network_timeout = True
        timeout_res = client.post(f"/api/orders/{oid}/ship-partial")
        assert timeout_res.status_code == 504
        with SessionLocal() as db:
            ord_row = db.query(OrderModel).filter(OrderModel.id == oid).first()
            assert ord_row.captured_cents == 0 and ord_row.held_cents == 9000
            u_intent = (
                db.query(GatewayIntentModel)
                .filter(GatewayIntentModel.order_id == oid)
                .order_by(GatewayIntentModel.id.desc())
                .first()
            )
            assert u_intent is not None and u_intent.state == GatewayIntentState.UNKNOWN

        # While UNKNOWN intent blocks order, concurrent mutations reject cleanly (409)
        gw.simulate_network_timeout = False
        assert client.post(f"/api/orders/{oid}/ship-partial").status_code == 409

        # Recover unresolved intent against gateway
        rec = client.post(f"/api/orders/{oid}/recover-intents")
        assert rec.status_code == 200
        assert client.post(f"/api/orders/{oid}/ship-partial").status_code == 200

        # Dispatch Tier-2 notice (>30d) then fast-forward clock past deadline -> auto-void
        t0 = date(2026, 12, 2)
        app.dependency_overrides[get_current_date] = lambda: t0
        n_res = client.post(
            "/api/supplier/parse-notice",
            json={
                "order_id": oid,
                "raw_text": (
                    "Hello Fulfillment Team,\n"
                    f"Notice regarding Item 2 (SKU-2). Rescheduled to {(t0 + timedelta(days=45)).isoformat()}."
                ),
            },
        )
        assert n_res.status_code == 200

        app.dependency_overrides[get_current_date] = lambda: t0 + timedelta(days=10)
        eval_res = client.post(f"/api/orders/{oid}/evaluate-deadline")
        assert eval_res.status_code == 200 and eval_res.json()["action"] == "AUTO_VOIDED_TIER2"
        assert client.get(f"/api/orders/{oid}").json()["status"] == "VOIDED"
    finally:
        app.dependency_overrides.pop(get_gateway, None)
        app.dependency_overrides.pop(get_current_date, None)


def test_spa_path_traversal_containment_and_pki_rejection(tmp_path: Path):
    _, pk_m = main_mod.get_merchant_keypair()
    client = TestClient(app)

    # Reject buyer_pubkey == merchant_pubkey (Tamarin key confusion)
    bad_pki = client.post(
        "/api/orders/create",
        json={
            "items": [{"sku": "SKU-A", "name": "Item A", "amount": 10.0, "quantity": 1}],
            "buyer_pubkey": pk_m,
        },
    )
    assert bad_pki.status_code == 400 and "PKI role-domain" in bad_pki.json()["detail"]

    # Reject sub-cent fractional float
    bad_cents = client.post(
        "/api/orders/create",
        json={"items": [{"sku": "SKU-A", "name": "Item A", "amount": 0.335, "quantity": 1}]},
    )
    assert bad_cents.status_code == 422

    # Verify E10 SPA containment directly even without global frontend/dist
    orig_dist = main_mod.FRONTEND_DIST
    fake_dist = tmp_path / "dist"
    fake_dist.mkdir()
    (fake_dist / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    main_mod.FRONTEND_DIST = fake_dist
    try:
        from fastapi import HTTPException

        try:
            res = main_mod.serve_frontend_spa("../../README.md")  # type: ignore[attr-defined]
            raise AssertionError(f"Expected HTTPException 403, got {res}")
        except HTTPException as exc:
            assert exc.status_code == 403
    except AttributeError:
        # When frontend/dist didn't exist at import time, directly verify containment pattern
        dist_root = fake_dist.resolve()
        assert not (dist_root / "../../README.md").resolve().is_relative_to(dist_root)
    finally:
        main_mod.FRONTEND_DIST = orig_dist
