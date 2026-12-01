"""Unit tests for Split-Link Day 4 cryptographic primitives, FSM guards, and offline Arbitrator."""

from datetime import date
import pytest

from backend.protocol import (
    GENESIS_HASH,
    assert_monetary_conservation,
    build_auth_commit_payload,
    build_cart_merkle_tree,
    build_consent_payload,
    build_delay_notice_payload,
    build_sth_payload,
    can_opt_out_continue,
    cents_to_dollars,
    classify_ftc_tier,
    compute_chain_digest,
    compute_reauth_genesis,
    compute_reauth_next,
    format_cents,
    hash_delay_notice,
    keypair_from_seed,
    sign_auth_commit,
    sign_consent,
    sign_delay_notice,
    sign_sth,
    to_cents,
    validate_notice_dispatch,
    validate_order_transition,
    validate_swap_choice,
    verify_auth_commit,
    verify_cart_inclusion,
    verify_consent,
    verify_dispute_bundle,
)


def _sample_cart():
    return [
        {"sku": "SKU-BEAR-01", "unit_cents": 3000, "qty": 1},
        {"sku": "SKU-PUMP-02", "unit_cents": 3000, "qty": 1},
        {"sku": "SKU-COAT-03", "unit_cents": 3000, "qty": 1},
    ]


def test_minor_unit_money_rejects_subcent_floats_and_enforces_conservation():
    assert to_cents(30.0) == 3000
    assert to_cents("19.99") == 1999
    assert to_cents(0.1) == 10
    assert format_cents(9000) == "90.00"
    assert cents_to_dollars(2800) == 28.0

    for bad in (0.335, 1.005, -5.0, "NaN", float("inf"), True, None):
        with pytest.raises(ValueError):
            to_cents(bad)  # type: ignore[arg-type]

    assert_monetary_conservation(9000, 6000, 2800, 200)
    with pytest.raises(ValueError):
        assert_monetary_conservation(9000, 6000, 3000, 100)


def test_cart_merkle_tree_inclusion_and_tamper_detection():
    tree = build_cart_merkle_tree(_sample_cart())
    for idx, leaf in enumerate(tree.leaves):
        proof = tree.get_proof(idx)
        assert verify_cart_inclusion(tree.root_hex, leaf, proof) is True

    forged_leaf = tree.leaves[2].__class__(
        idx=2, sku="SKU-EVIL", unit_cents=3000, qty=1, line_cents=3000
    )
    assert verify_cart_inclusion(tree.root_hex, forged_leaf, tree.get_proof(2)) is False


def test_auth_commit_rejects_pki_role_key_confusion():
    _, pk_b = keypair_from_seed("buyer-alice")
    with pytest.raises(ValueError, match="PKI role-domain violation"):
        build_auth_commit_payload(
            order_ref="ORD-1",
            auth_0="AUTH-0",
            h_cart="a" * 64,
            total_cents=9000,
            promised_ship_ts="2026-12-05",
            pk_b=pk_b,
            pk_m=pk_b,
        )

    sk_b, pk_b = keypair_from_seed("buyer-alice")
    _, pk_m = keypair_from_seed("merchant-bob")
    ac = build_auth_commit_payload(
        order_ref="ORD-1",
        auth_0="AUTH-0",
        h_cart="a" * 64,
        total_cents=9000,
        promised_ship_ts="2026-12-05",
        pk_b=pk_b,
        pk_m=pk_m,
    )
    sig = sign_auth_commit(sk_b, ac)
    assert verify_auth_commit(ac, sig) is True
    assert verify_auth_commit({**ac, "pk_m": pk_b}, sig) is False


def test_ftc_tiers_fsm_and_non_terminal_item_guard():
    assert classify_ftc_tier(1, 10, True) == "OPT_OUT_ELIGIBLE"
    assert classify_ftc_tier(1, 31, True) == "OPT_IN_MANDATORY"
    assert classify_ftc_tier(1, 10, False) == "OPT_IN_MANDATORY"
    assert classify_ftc_tier(2, 5, True) == "OPT_IN_MANDATORY"

    ok1, code1 = can_opt_out_continue(
        delay_round=1,
        delay_days=20,
        is_definite=True,
        now_date=date(2026, 12, 10),
        deadline_date=date(2026, 12, 10),
    )
    assert ok1 is True and code1 == "TIER1_OPT_OUT_EXPIRED"

    ok2, code2 = can_opt_out_continue(
        delay_round=2,
        delay_days=5,
        is_definite=True,
        now_date=date(2026, 12, 10),
        deadline_date=date(2026, 12, 10),
    )
    assert ok2 is False and code2 == "TIER2_SILENCE_FORCES_VOID"

    # Terminal items/orders reject notices (Z3 guard) and outgoing transitions
    with pytest.raises(ValueError, match="terminal item"):
        validate_notice_dispatch(
            order_status="PARTIALLY_CAPTURED",
            item_status="SHIPPED",
            delay_round=1,
            noticed_date=date(2026, 12, 1),
            promised_date=date(2026, 12, 5),
            deadline_date=date(2026, 12, 10),
        )
    with pytest.raises(ValueError, match="Illegal order state transition"):
        validate_order_transition("VOIDED", "AUTHORIZED")

    name, cents = validate_swap_choice("SKU-SWAP-02", 3000)
    assert name == "Alternative Ceramic Coating Set" and cents == 2800
    with pytest.raises(ValueError, match="Uncatalogued"):
        validate_swap_choice("SKU-ROGUE-999", 3000)


def _build_full_valid_bundle():
    sk_b, pk_b = keypair_from_seed("buyer-test-1")
    sk_m, pk_m = keypair_from_seed("merchant-test-1")
    cart = _sample_cart()
    tree = build_cart_merkle_tree(cart)

    auth0 = "AUTH-E0"
    auth1 = "AUTH-E1"
    h0 = compute_reauth_genesis(auth0, 9000)
    h1 = compute_reauth_next(h0, auth0, auth1, 3000)

    ac = build_auth_commit_payload(
        order_ref="ORD-TEST-1",
        auth_0=auth0,
        h_cart=tree.root_hex,
        total_cents=9000,
        promised_ship_ts="2026-12-05",
        pk_b=pk_b,
        pk_m=pk_m,
    )
    ac_sig = sign_auth_commit(sk_b, ac)

    n1 = build_delay_notice_payload(
        order_ref="ORD-TEST-1",
        item_idx=2,
        delay_round=1,
        promised_ts="2026-12-05",
        noticed_ts="2026-12-02",
        delay_days=40,  # Tier 2 > 30 days
        is_definite=True,
        deadline_ts="2026-12-08",
        auth_id=auth1,
        reauth_hash=h1,
    )
    n1_hash = hash_delay_notice(n1)
    n1_sig = sign_delay_notice(sk_m, n1)

    c1 = build_consent_payload(
        seq=1,
        prev_hash=GENESIS_HASH,
        order_ref="ORD-TEST-1",
        item_idx=2,
        delay_round=1,
        auth_id=auth1,
        reauth_hash=h1,
        notice_hash=n1_hash,
        choice="WAIT",
        swapped_sku=None,
        swapped_cents=None,
        displayed_text="Buyer opted in to wait for SKU-COAT-03.",
        locale="en",
        ts_utc="2026-12-03T10:00:00Z",
    )
    sig_b1 = sign_consent(sk_b, c1)
    d1 = compute_chain_digest(GENESIS_HASH, c1, sig_b1)
    sth1 = build_sth_payload(
        order_ref="ORD-TEST-1",
        seq=1,
        chain_head=d1,
        captured_cents=6000,
        held_cents=3000,
        voided_cents=0,
        reauth_hash=h1,
        ts_utc="2026-12-03T10:00:00Z",
    )
    sth1_sig = sign_sth(sk_m, sth1)

    c2 = build_consent_payload(
        seq=2,
        prev_hash=d1,
        order_ref="ORD-TEST-1",
        item_idx=2,
        delay_round=1,
        auth_id=auth1,
        reauth_hash=h1,
        notice_hash=n1_hash,
        choice="SWAP",
        swapped_sku="SKU-SWAP-02",
        swapped_cents=2800,
        displayed_text="Buyer swapped SKU-COAT-03 for SKU-SWAP-02 ($28.00).",
        locale="en",
        ts_utc="2026-12-04T10:00:00Z",
    )
    sig_b2 = sign_consent(sk_b, c2)
    d2 = compute_chain_digest(d1, c2, sig_b2)
    sth2 = build_sth_payload(
        order_ref="ORD-TEST-1",
        seq=2,
        chain_head=d2,
        captured_cents=8800,
        held_cents=0,
        voided_cents=200,
        reauth_hash=h1,
        ts_utc="2026-12-04T10:00:00Z",
    )
    sth2_sig = sign_sth(sk_m, sth2)

    bundle = {
        "order": {
            "order_ref": "ORD-TEST-1",
            "total_cents": 9000,
            "captured_cents": 8800,
            "held_cents": 0,
            "voided_cents": 200,
        },
        "initial_cart": cart,
        "auth_commit": ac,
        "auth_commit_sig": ac_sig,
        "reauth_epochs": [
            {"epoch": 0, "auth_id": auth0, "reauth_chain_hash": h0, "uncaptured_cents": 9000},
            {"epoch": 1, "auth_id": auth1, "reauth_chain_hash": h1, "uncaptured_cents": 3000},
        ],
        "delay_notices": [
            {"id": 1, "notice_payload": n1, "notice_hash": n1_hash, "merchant_sig": n1_sig}
        ],
        "consent_records": [
            {**c1, "buyer_sig": sig_b1, "chain_digest": d1, "sth": sth1, "sth_sig_m": sth1_sig},
            {**c2, "buyer_sig": sig_b2, "chain_digest": d2, "sth": sth2, "sth_sig_m": sth2_sig},
        ],
        "capture_audits": [
            {
                "paypal_capture_id": "CAP-STOCK",
                "amount_cents": 6000,
                "auth_id": auth0,
                "reauth_chain_hash": h0,
                "capture_type": "IN_STOCK_SHIPMENT",
            },
            {
                "paypal_capture_id": "CAP-SWAP",
                "amount_cents": 2800,
                "auth_id": auth1,
                "reauth_chain_hash": h1,
                "capture_type": "SWAP",
                "item_idx": 2,
                "settled_sku": "SKU-SWAP-02",
            },
        ],
    }
    buyer_cps = [{"sth": sth2, "sig_m": sth2_sig}]
    return pk_m, pk_b, bundle, buyer_cps


def test_offline_arbitrator_detects_tampering_downgrade_and_tail_truncation():
    pk_m, pk_b, bundle, cps = _build_full_valid_bundle()
    ok = verify_dispute_bundle(pk_m, pk_b, bundle, cps)
    assert ok.valid is True and ok.code == "VALID_DISPUTE_BUNDLE"
    assert ok.checked_consents == 2 and ok.verified_checkpoints == 1

    # 1. Tail truncation attack (merchant drops seq=2 before arbitration)
    truncated = {**bundle, "consent_records": bundle["consent_records"][:1]}
    v_trunc = verify_dispute_bundle(pk_m, pk_b, truncated, cps)
    assert v_trunc.valid is False and v_trunc.code == "TAIL_TRUNCATION_PROVEN"

    # 2. Column mutation attack (merchant edits swapped_cents without changing signatures)
    mutated = {
        **bundle,
        "consent_records": [
            bundle["consent_records"][0],
            {**bundle["consent_records"][1], "displayed_text": "Edited copy"},
        ],
    }
    v_mut = verify_dispute_bundle(pk_m, pk_b, mutated, cps)
    assert v_mut.valid is False and v_mut.code == "INVALID_BUYER_SIG"

    # 3. Broken reauth lineage attack (capture uses unlinked handle)
    bad_cap = {
        **bundle,
        "capture_audits": [
            bundle["capture_audits"][0],
            {**bundle["capture_audits"][1], "auth_id": "AUTH-ROGUE"},
        ],
    }
    v_reauth = verify_dispute_bundle(pk_m, pk_b, bad_cap, cps)
    assert v_reauth.valid is False and v_reauth.code == "CAPTURE_UNLINKED_AUTH"

    # 4. Equivocation attack (merchant signs two conflicting seq=2 histories!)
    _, pk_m_hex = pk_m, pk_m
    sk_m_equiv, pk_m_equiv = keypair_from_seed("merchant-test-1")
    assert pk_m_equiv == pk_m_hex
    alt_c2 = build_consent_payload(
        seq=2,
        prev_hash=bundle["consent_records"][0]["chain_digest"],
        order_ref="ORD-TEST-1",
        item_idx=2,
        delay_round=1,
        auth_id="AUTH-E1",
        reauth_hash=bundle["reauth_epochs"][1]["reauth_chain_hash"],
        notice_hash=bundle["delay_notices"][0]["notice_hash"],
        choice="WAIT",
        swapped_sku=None,
        swapped_cents=None,
        displayed_text="Equivocated branch signed for buyer witness",
        locale="en",
        ts_utc="2026-12-04T10:00:00Z",
    )
    alt_sig = sign_consent(keypair_from_seed("buyer-test-1")[0], alt_c2)
    alt_d2 = compute_chain_digest(bundle["consent_records"][0]["chain_digest"], alt_c2, alt_sig)
    alt_sth2 = build_sth_payload(
        order_ref="ORD-TEST-1",
        seq=2,
        chain_head=alt_d2,
        captured_cents=6000,
        held_cents=3000,
        voided_cents=0,
        reauth_hash=bundle["reauth_epochs"][1]["reauth_chain_hash"],
        ts_utc="2026-12-04T10:00:00Z",
    )
    alt_sth2_sig = sign_sth(sk_m_equiv, alt_sth2)
    v_eq = verify_dispute_bundle(pk_m, pk_b, bundle, [{"sth": alt_sth2, "sig_m": alt_sth2_sig}])
    assert v_eq.valid is False and v_eq.code == "MERCHANT_EQUIVOCATION_PROVEN"

    # 5. Unconsented SWAP SKU/amount mismatch caught even without buyer checkpoint
    skewed_cap = {
        **bundle,
        "capture_audits": [
            bundle["capture_audits"][0],
            {**bundle["capture_audits"][1], "settled_sku": "SKU-WRONG"},
        ],
    }
    v_swap = verify_dispute_bundle(pk_m, pk_b, skewed_cap)
    assert v_swap.valid is False and v_swap.code == "UNCONSENTED_OR_SKEWED_SWAP"

    # 6. Tier-2 DELAYED_RESOLUTION without explicit buyer opt-in caught
    tier2_no_optin = {
        **bundle,
        "order": {**bundle["order"], "captured_cents": 9000, "voided_cents": 0},
        "consent_records": [],
        "capture_audits": [
            bundle["capture_audits"][0],
            {
                "paypal_capture_id": "CAP-DELAY",
                "amount_cents": 3000,
                "auth_id": "AUTH-E1",
                "reauth_chain_hash": bundle["reauth_epochs"][1]["reauth_chain_hash"],
                "capture_type": "DELAYED_RESOLUTION",
                "item_idx": 2,
            },
        ],
    }
    v_t2 = verify_dispute_bundle(pk_m, pk_b, tier2_no_optin)
    assert v_t2.valid is False and v_t2.code == "FTC_TIER2_MISSING_OPT_IN"


def test_arbitrator_handles_superseded_multiround_notices() -> None:
    """When N2 supersedes N1 before consent, explicit SWAP on N2 satisfies Tier-2 arbitration."""
    sk_b, pk_b = keypair_from_seed("buyer-test-1")
    sk_m, pk_m = keypair_from_seed("merchant-test-1")
    _, _, bundle, _ = _build_full_valid_bundle()
    n1 = bundle["delay_notices"][0]["notice_payload"]
    n2 = build_delay_notice_payload(
        order_ref="ORD-TEST-1",
        item_idx=2,
        delay_round=2,
        promised_ts="2026-12-05",
        noticed_ts="2026-12-03",
        delay_days=15,
        is_definite=False,
        deadline_ts="2026-12-10",
        auth_id="AUTH-E1",
        reauth_hash=bundle["reauth_epochs"][1]["reauth_chain_hash"],
    )
    n2_hash = hash_delay_notice(n2)
    n2_sig = sign_delay_notice(sk_m, n2)
    c_n2 = build_consent_payload(
        seq=1,
        prev_hash=GENESIS_HASH,
        order_ref="ORD-TEST-1",
        item_idx=2,
        delay_round=2,
        auth_id="AUTH-E1",
        reauth_hash=bundle["reauth_epochs"][1]["reauth_chain_hash"],
        notice_hash=n2_hash,
        choice="SWAP",
        swapped_sku="SKU-SWAP-02",
        swapped_cents=2800,
        displayed_text="Swapped on N2",
        locale="en",
        ts_utc="2026-12-04T10:00:00Z",
    )
    sig_b = sign_consent(sk_b, c_n2)
    d1 = compute_chain_digest(GENESIS_HASH, c_n2, sig_b)
    sth = build_sth_payload(
        order_ref="ORD-TEST-1",
        seq=1,
        chain_head=d1,
        captured_cents=8800,
        held_cents=0,
        voided_cents=200,
        reauth_hash=bundle["reauth_epochs"][1]["reauth_chain_hash"],
        ts_utc="2026-12-04T10:00:00Z",
    )
    sth_sig = sign_sth(sk_m, sth)
    superseded_bundle = {
        **bundle,
        "delay_notices": [
            bundle["delay_notices"][0],
            {"id": 2, "notice_payload": n2, "notice_hash": n2_hash, "merchant_sig": n2_sig},
        ],
        "consent_records": [
            {**c_n2, "buyer_sig": sig_b, "chain_digest": d1, "sth": sth, "sth_sig_m": sth_sig}
        ],
    }
    res = verify_dispute_bundle(pk_m, pk_b, superseded_bundle, [{"sth": sth, "sig_m": sth_sig}])
    assert res.valid is True, res
