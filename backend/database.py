"""
AuthHorizon Database Engine & Session Management (`Split-Link` Minor-Unit SQLite WAL)
"""

from datetime import datetime, timedelta, timezone
import os
import uuid

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from backend.models import (
    Base,
    BuyerConsentModel,
    CaptureAuditModel,
    Confidence,
    ConsentChoice,
    DelayNoticeModel,
    GatewayEventLogModel,
    LineItemModel,
    LineItemStatus,
    NoticeStatus,
    OrderModel,
    OrderStatus,
    ReauthEpochModel,
)
from backend.protocol.merkle import build_cart_merkle_tree, canonical_json
from backend.protocol.receipts import (
    GENESIS_HASH,
    build_auth_commit_payload,
    build_consent_payload,
    build_delay_notice_payload,
    build_sth_payload,
    compute_chain_digest,
    compute_reauth_genesis,
    hash_delay_notice,
    sign_auth_commit,
    sign_consent,
    sign_delay_notice,
    sign_sth,
)
from backend.risk.models import RiskAssessmentModel, SupplierNodeModel, SupplierSKUMapping  # noqa: F401

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./authhorizon.db")

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
    echo=False,
)

if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _table_columns(conn, table_name: str) -> set[str]:
    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def _apply_sqlite_migrations() -> None:
    """Detect legacy v0 float schema cleanly and ensure Split-Link integer minor-unit tables exist."""
    if not DATABASE_URL.startswith("sqlite"):
        return
    with engine.connect() as conn:
        cols = _table_columns(conn, "orders")
        # Legacy v0 float schema had `total_amount FLOAT NOT NULL` without `total_cents`.
        if cols and "total_amount" in cols and "total_cents" not in cols:
            conn.close()
            Base.metadata.drop_all(bind=engine)
            Base.metadata.create_all(bind=engine)


def init_db() -> None:
    """Create all tables in SQLite and migrate legacy float schemas to Split-Link minor units."""
    Base.metadata.create_all(bind=engine)
    _apply_sqlite_migrations()

    if os.getenv("AUTO_SEED_DEMO_DATA", "true").lower() == "true":
        with SessionLocal() as db:
            seed_demo_data(db)


def _attach_splitlink_checkout_metadata(
    db: Session,
    order: OrderModel,
    cart_specs: list[dict],
    auth_0: str,
    sk_b: str,
    pk_b: str,
    pk_m: str,
    promised_ship_at: datetime,
    uncaptured_cents: int,
) -> tuple[str, str]:
    """Attach CartMerkleTree root, Buyer AuthCommit signature, and Epoch-0 ReauthEpoch row."""
    tree = build_cart_merkle_tree(cart_specs)
    h_reauth0 = compute_reauth_genesis(auth_0, int(order.total_cents))
    commit_payload = build_auth_commit_payload(
        order_ref=order.paypal_order_id,
        auth_0=auth_0,
        h_cart=tree.root_hex,
        total_cents=int(order.total_cents),
        promised_ship_ts=promised_ship_at.date().isoformat(),
        pk_b=pk_b,
        pk_m=pk_m,
    )
    order.buyer_pubkey = pk_b
    order.merchant_pubkey = pk_m
    order.cart_merkle_root = tree.root_hex
    order.auth_commit_sig = sign_auth_commit(sk_b, commit_payload)
    order.promised_ship_at = promised_ship_at
    order.reauth_epoch = 0
    order.reauth_chain_hash = h_reauth0

    db.add(
        ReauthEpochModel(
            order_id=order.id,
            epoch=0,
            auth_id=auth_0,
            prev_auth_id=None,
            reauth_chain_hash=h_reauth0,
            uncaptured_cents=uncaptured_cents,
            retired=False,
        )
    )
    return tree.root_hex, h_reauth0


def seed_demo_data(db: Session) -> None:
    """Seed 3 Split-Link demonstration orders backed by integer cents and Ed25519 chains."""
    from backend.evidence import get_demo_buyer_keypair, get_merchant_keypair
    from backend.risk.engine import assess_order_risk

    if db.query(OrderModel).count() > 0:
        return

    now = datetime.now(timezone.utc)
    sk_m, pk_m = get_merchant_keypair()
    sk_b, pk_b = get_demo_buyer_keypair("seed-orders")
    buyer_fp = f"ED25519-{pk_b[:12]}"
    promised_date = (now + timedelta(days=2)).date()
    promised_dt = datetime(promised_date.year, promised_date.month, promised_date.day, tzinfo=timezone.utc)

    base_cart = [
        {"sku": "SKU-BEAR-01", "name": "Precision Bearings (Set of 4)", "unit_cents": 3000, "qty": 1},
        {"sku": "SKU-PUMP-02", "name": "Hydraulic Pump Assembly", "unit_cents": 3000, "qty": 1},
        {"sku": "SKU-COAT-03", "name": "Ceramic Coating Kit Industrial", "unit_cents": 3000, "qty": 1},
    ]

    # ── Demo Order 1: Fresh Authorization ($90.00 held) ──────────
    ord1 = OrderModel(
        paypal_order_id="81R116453E1577428-DEMO1",
        auth_id="AUTH-DEMO1-90-HELD",
        total_cents=9000,
        captured_cents=0,
        held_cents=9000,
        voided_cents=0,
        currency="USD",
        status=OrderStatus.AUTHORIZED,
        created_at=now - timedelta(hours=2),
        auth_created_at=now - timedelta(hours=2),
        auth_expires_at=now - timedelta(hours=2) + timedelta(days=29),
    )
    db.add(ord1)
    db.flush()

    for idx, item in enumerate(base_cart):
        db.add(
            LineItemModel(
                order_id=ord1.id,
                item_idx=idx,
                sku=item["sku"],
                name=item["name"],
                unit_cents=item["unit_cents"],
                line_cents=item["unit_cents"],
                quantity=1,
                status=LineItemStatus.IN_STOCK,
            )
        )
    _attach_splitlink_checkout_metadata(
        db, ord1, base_cart, ord1.auth_id, sk_b, pk_b, pk_m, promised_dt, 9000
    )
    db.add(
        GatewayEventLogModel(
            order_id=ord1.id,
            action="AUTHORIZE",
            request_id=f"REQ-SEED-ORD1-{uuid.uuid4().hex[:8]}",
            endpoint="/v2/checkout/orders/81R116453E1577428-DEMO1/authorize",
            status_code=201,
            reconciler_status="VERIFIED",
            reconciler_message="Authorized hold for $90.00 (9000c) with Split-Link AuthCommit",
            paypal_resource_id="AUTH-DEMO1-90-HELD",
            created_at=now - timedelta(hours=2),
        )
    )

    # ── Demo Order 2: Partially Captured ($60.00 captured, $30.00 held) ───
    ord2 = OrderModel(
        paypal_order_id="59T782341M9012345-DEMO2",
        auth_id="AUTH-DEMO2-60-PARTIAL",
        total_cents=9000,
        captured_cents=6000,
        held_cents=3000,
        voided_cents=0,
        currency="USD",
        status=OrderStatus.PARTIALLY_CAPTURED,
        created_at=now - timedelta(hours=5),
        auth_created_at=now - timedelta(hours=5),
        auth_expires_at=now - timedelta(hours=5) + timedelta(days=29),
    )
    db.add(ord2)
    db.flush()

    statuses_ord2 = [LineItemStatus.SHIPPED, LineItemStatus.SHIPPED, LineItemStatus.DELAYED]
    for idx, (item, st) in enumerate(zip(base_cart, statuses_ord2)):
        db.add(
            LineItemModel(
                order_id=ord2.id,
                item_idx=idx,
                sku=item["sku"],
                name=item["name"],
                unit_cents=item["unit_cents"],
                line_cents=item["unit_cents"],
                quantity=1,
                status=st,
                is_delayed=(st == LineItemStatus.DELAYED),
            )
        )
    _, ord2_h0 = _attach_splitlink_checkout_metadata(
        db, ord2, base_cart, ord2.auth_id, sk_b, pk_b, pk_m, promised_dt, 3000
    )
    db.add(
        CaptureAuditModel(
            order_id=ord2.id,
            paypal_capture_id="CAP-DEMO2-60-PARTIAL",
            amount_cents=6000,
            currency="USD",
            final_capture=False,
            request_id=f"REQ-SEED-CAP-ORD2-{uuid.uuid4().hex[:8]}",
            auth_id=ord2.auth_id,
            reauth_epoch=0,
            reauth_chain_hash=ord2_h0,
            capture_type="IN_STOCK_SHIPMENT",
            webhook_verified=True,
            webhook_verified_at=now - timedelta(hours=4),
            created_at=now - timedelta(hours=4),
        )
    )
    db.add(
        GatewayEventLogModel(
            order_id=ord2.id,
            action="PARTIAL_CAPTURE",
            request_id=f"REQ-SEED-CAP-ORD2-{uuid.uuid4().hex[:8]}",
            endpoint="/v2/payments/authorizations/AUTH-DEMO2-60-PARTIAL/capture",
            status_code=201,
            reconciler_status="VERIFIED",
            reconciler_message="Captured $60.00 (6000c), remaining hold $30.00 (3000c) verified",
            paypal_resource_id="CAP-DEMO2-60-PARTIAL",
            created_at=now - timedelta(hours=4),
        )
    )

    ord2_notice_dt = now - timedelta(hours=3)
    ord2_ship_date = (now + timedelta(days=10)).date()
    ord2_deadline_date = (now + timedelta(days=7)).date()
    n2_payload = build_delay_notice_payload(
        order_ref=ord2.paypal_order_id,
        item_idx=2,
        delay_round=1,
        promised_ts=promised_date.isoformat(),
        noticed_ts=ord2_notice_dt.date().isoformat(),
        delay_days=8,
        is_definite=True,
        deadline_ts=ord2_deadline_date.isoformat(),
        auth_id=ord2.auth_id,
        reauth_hash=ord2_h0,
    )
    db.add(
        DelayNoticeModel(
            order_id=ord2.id,
            item_idx=2,
            delay_round=1,
            delay_days=8,
            is_definite=True,
            ftc_tier="OPT_OUT_ELIGIBLE",
            promised_ts=promised_date.isoformat(),
            deadline_ts=ord2_deadline_date.isoformat(),
            auth_id_bound=ord2.auth_id,
            reauth_chain_hash=ord2_h0,
            notice_hash=hash_delay_notice(n2_payload),
            merchant_sig=sign_delay_notice(sk_m, n2_payload),
            raw_text=(
                "Sehr geehrte Damen und Herren,\n"
                "aufgrund eines unvorhergesehenen Lieferengpasses bei unserem Vorlieferanten für die Platine (SKU-COAT-03) "
                "müssen wir Ihnen mitteilen, dass sich die Auslieferung verzögert.\n"
                f"Wir erwarten die Charge voraussichtlich am {ord2_ship_date.isoformat()} versandbereit zu haben.\n"
                "Mit freundlichen Grüßen,\nKlaus Schmidt, Logistikleitung"
            ),
            language="de",
            extracted_sku="SKU-COAT-03",
            extracted_item_name="Ceramic Coating Kit Industrial",
            new_ship_date=ord2_ship_date.isoformat(),
            reason="Lieferverzögerung wegen Engpässen im Zolllager",
            confidence_sku=Confidence.HIGH,
            confidence_date=Confidence.HIGH,
            confidence_reason=Confidence.HIGH,
            status=NoticeStatus.APPROVED,
            buyer_locale="en",
            buyer_message=(
                f"Your order has been partially shipped. However, 'Ceramic Coating Kit Industrial' is delayed and estimated to ship on {ord2_ship_date.isoformat()}. "
                "A temporary pre-authorization hold of $30.00 remains on your PayPal account and will only be captured when shipped. "
                "You may choose to wait, swap to an in-stock item, or cancel."
            ),
            created_at=ord2_notice_dt,
        )
    )

    # ── Demo Order 3: Completed with SWAP ($88.00 captured, $2.00 voided, Split-Link Ed25519 chain) ──
    ord3_created = now - timedelta(hours=8)
    ord3_promised = (ord3_created + timedelta(days=2)).date()
    ord3_promised_dt = datetime(ord3_promised.year, ord3_promised.month, ord3_promised.day, tzinfo=timezone.utc)
    ord3 = OrderModel(
        paypal_order_id="12W456789K1234567-DEMO3",
        auth_id="AUTH-DEMO3-COMPLETED",
        total_cents=9000,
        captured_cents=8800,
        held_cents=0,
        voided_cents=200,
        currency="USD",
        status=OrderStatus.COMPLETED,
        created_at=ord3_created,
        auth_created_at=ord3_created,
    )
    db.add(ord3)
    db.flush()

    db.add(LineItemModel(
        order_id=ord3.id, item_idx=0, sku="SKU-BEAR-01",
        name="Precision Bearings (Set of 4)", unit_cents=3000, line_cents=3000,
        quantity=1, status=LineItemStatus.SHIPPED,
    ))
    db.add(LineItemModel(
        order_id=ord3.id, item_idx=1, sku="SKU-PUMP-02",
        name="Hydraulic Pump Assembly", unit_cents=3000, line_cents=3000,
        quantity=1, status=LineItemStatus.SHIPPED,
    ))
    db.add(LineItemModel(
        order_id=ord3.id, item_idx=2, sku="SKU-SWAP-02",
        name="Alternative Ceramic Coating Set", unit_cents=3000, line_cents=3000,
        quantity=1, status=LineItemStatus.SWAPPED, original_sku="SKU-COAT-03",
    ))

    _, ord3_h0 = _attach_splitlink_checkout_metadata(
        db, ord3, base_cart, ord3.auth_id, sk_b, pk_b, pk_m, ord3_promised_dt, 0
    )

    ord3_notice_dt = now - timedelta(hours=7, minutes=45)
    ord3_deadline = (ord3_notice_dt + timedelta(days=7)).date()
    ord3_new_ship = (ord3_notice_dt + timedelta(days=12)).date()
    n3_payload = build_delay_notice_payload(
        order_ref=ord3.paypal_order_id,
        item_idx=2,
        delay_round=1,
        promised_ts=ord3_promised.isoformat(),
        noticed_ts=ord3_notice_dt.date().isoformat(),
        delay_days=10,
        is_definite=True,
        deadline_ts=ord3_deadline.isoformat(),
        auth_id=ord3.auth_id,
        reauth_hash=ord3_h0,
    )
    n3_hash = hash_delay_notice(n3_payload)
    db.add(
        DelayNoticeModel(
            order_id=ord3.id,
            item_idx=2,
            delay_round=1,
            delay_days=10,
            is_definite=True,
            ftc_tier="OPT_OUT_ELIGIBLE",
            promised_ts=ord3_promised.isoformat(),
            deadline_ts=ord3_deadline.isoformat(),
            auth_id_bound=ord3.auth_id,
            reauth_chain_hash=ord3_h0,
            notice_hash=n3_hash,
            merchant_sig=sign_delay_notice(sk_m, n3_payload),
            raw_text="Delay notification for SKU-COAT-03 due to upstream coating batch inspection.",
            language="en",
            extracted_sku="SKU-COAT-03",
            extracted_item_name="Ceramic Coating Kit Industrial",
            new_ship_date=ord3_new_ship.isoformat(),
            reason="Upstream coating batch inspection",
            confidence_sku=Confidence.HIGH,
            confidence_date=Confidence.HIGH,
            confidence_reason=Confidence.HIGH,
            status=NoticeStatus.APPROVED,
            buyer_locale="en",
            buyer_message="Ceramic Coating Kit Industrial is delayed.",
            created_at=ord3_notice_dt,
        )
    )

    db.add(
        CaptureAuditModel(
            order_id=ord3.id,
            paypal_capture_id="CAP-DEMO3-60-PARTIAL",
            amount_cents=6000,
            currency="USD",
            final_capture=False,
            request_id=f"REQ-SEED-CAP1-ORD3-{uuid.uuid4().hex[:8]}",
            auth_id=ord3.auth_id,
            reauth_epoch=0,
            reauth_chain_hash=ord3_h0,
            capture_type="IN_STOCK_SHIPMENT",
            webhook_verified=True,
            webhook_verified_at=now - timedelta(hours=7),
            created_at=now - timedelta(hours=7),
        )
    )
    db.add(
        CaptureAuditModel(
            order_id=ord3.id,
            paypal_capture_id="CAP-DEMO3-28-SWAP",
            amount_cents=2800,
            currency="USD",
            final_capture=True,
            request_id=f"REQ-SEED-CAP2-ORD3-{uuid.uuid4().hex[:8]}",
            auth_id=ord3.auth_id,
            reauth_epoch=0,
            reauth_chain_hash=ord3_h0,
            item_idx=2,
            settled_sku="SKU-SWAP-02",
            capture_type="SWAP",
            webhook_verified=True,
            webhook_verified_at=now - timedelta(hours=6),
            created_at=now - timedelta(hours=6),
        )
    )

    # Block 1: Ed25519 WAIT Consent + STH_1
    ts1_dt = now - timedelta(hours=7, minutes=30)
    ts1_str = ts1_dt.isoformat()
    text1 = "Buyer consented to wait for 'Ceramic Coating Kit Industrial'. Holding $30.00 until revised fulfillment."
    c1_payload = build_consent_payload(
        seq=1,
        prev_hash=GENESIS_HASH,
        order_ref=ord3.paypal_order_id,
        item_idx=2,
        delay_round=1,
        auth_id=ord3.auth_id,
        reauth_hash=ord3_h0,
        notice_hash=n3_hash,
        choice="WAIT",
        swapped_sku=None,
        swapped_cents=None,
        displayed_text=text1,
        locale="en",
        ts_utc=ts1_str,
    )
    sig_b1 = sign_consent(sk_b, c1_payload)
    digest1 = compute_chain_digest(GENESIS_HASH, c1_payload, sig_b1)
    sth1 = build_sth_payload(
        order_ref=ord3.paypal_order_id,
        seq=1,
        chain_head=digest1,
        captured_cents=6000,
        held_cents=3000,
        voided_cents=0,
        reauth_hash=ord3_h0,
        ts_utc=ts1_str,
    )
    db.add(
        BuyerConsentModel(
            order_id=ord3.id,
            seq_num=1,
            item_idx=2,
            delay_round=1,
            buyer_id=buyer_fp,
            buyer_pubkey=pk_b,
            buyer_sig=sig_b1,
            auth_id=ord3.auth_id,
            reauth_chain_hash=ord3_h0,
            notice_hash=n3_hash,
            choice=ConsentChoice.WAIT,
            displayed_text=text1,
            locale="en",
            prev_hash=GENESIS_HASH,
            consent_hash=digest1,
            canonical_payload=canonical_json(c1_payload),
            sth_seq=1,
            sth_json=canonical_json(sth1),
            sth_sig_m=sign_sth(sk_m, sth1),
            timestamp=ts1_dt,
        )
    )

    # Block 2: Ed25519 SWAP Consent + STH_2
    ts2_dt = now - timedelta(hours=6)
    ts2_str = ts2_dt.isoformat()
    text2 = "Buyer consented to swap 'Ceramic Coating Kit Industrial' for 'Alternative Ceramic Coating Set' at $28.00."
    c2_payload = build_consent_payload(
        seq=2,
        prev_hash=digest1,
        order_ref=ord3.paypal_order_id,
        item_idx=2,
        delay_round=1,
        auth_id=ord3.auth_id,
        reauth_hash=ord3_h0,
        notice_hash=n3_hash,
        choice="SWAP",
        swapped_sku="SKU-SWAP-02",
        swapped_cents=2800,
        displayed_text=text2,
        locale="en",
        ts_utc=ts2_str,
    )
    sig_b2 = sign_consent(sk_b, c2_payload)
    digest2 = compute_chain_digest(digest1, c2_payload, sig_b2)
    sth2 = build_sth_payload(
        order_ref=ord3.paypal_order_id,
        seq=2,
        chain_head=digest2,
        captured_cents=8800,
        held_cents=0,
        voided_cents=200,
        reauth_hash=ord3_h0,
        ts_utc=ts2_str,
    )
    db.add(
        BuyerConsentModel(
            order_id=ord3.id,
            seq_num=2,
            item_idx=2,
            delay_round=1,
            buyer_id=buyer_fp,
            buyer_pubkey=pk_b,
            buyer_sig=sig_b2,
            auth_id=ord3.auth_id,
            reauth_chain_hash=ord3_h0,
            notice_hash=n3_hash,
            choice=ConsentChoice.SWAP,
            swapped_sku="SKU-SWAP-02",
            swapped_item_name="Alternative Ceramic Coating Set",
            swapped_cents=2800,
            displayed_text=text2,
            locale="en",
            prev_hash=digest1,
            consent_hash=digest2,
            canonical_payload=canonical_json(c2_payload),
            sth_seq=2,
            sth_json=canonical_json(sth2),
            sth_sig_m=sign_sth(sk_m, sth2),
            timestamp=ts2_dt,
        )
    )

    db.add(
        GatewayEventLogModel(
            order_id=ord3.id,
            action="SWAP_CAPTURE",
            request_id=f"REQ-SEED-CAP2-ORD3-{uuid.uuid4().hex[:8]}",
            endpoint="/v2/payments/authorizations/AUTH-DEMO3-COMPLETED/capture",
            status_code=201,
            reconciler_status="VERIFIED",
            reconciler_message="Captured swap item 'Alternative Ceramic Coating Set' for $28.00 (2800c) with final_capture=true",
            paypal_resource_id="CAP-DEMO3-28-SWAP",
            created_at=ts2_dt,
        )
    )

    if db.query(SupplierNodeModel).count() == 0:
        sup_a = SupplierNodeModel(
            supplier_code="SUP-US-PRIME",
            name="PrimeParts USA (Ohio Warehouse)",
            region="US",
            total_orders_fulfilled=500,
            on_time_deliveries=480,
            late_deliveries=20,
            avg_delay_days=2.0,
            port_congestion_factor=0.05,
            weather_risk_factor=0.03,
            geopolitical_risk_factor=0.01,
        )
        sup_b = SupplierNodeModel(
            supplier_code="SUP-EU-LOGISTICS",
            name="EuroLogistik GmbH (Hamburg)",
            region="DE",
            total_orders_fulfilled=300,
            on_time_deliveries=240,
            late_deliveries=60,
            avg_delay_days=5.5,
            port_congestion_factor=0.35,
            weather_risk_factor=0.15,
            geopolitical_risk_factor=0.10,
        )
        sup_c = SupplierNodeModel(
            supplier_code="SUP-ASIA-SHENZHEN",
            name="Shenzhen Components Ltd",
            region="CN",
            total_orders_fulfilled=200,
            on_time_deliveries=110,
            late_deliveries=90,
            avg_delay_days=12.0,
            port_congestion_factor=0.75,
            weather_risk_factor=0.30,
            geopolitical_risk_factor=0.65,
        )
        db.add_all([sup_a, sup_b, sup_c])
        db.flush()

        db.add(SupplierSKUMapping(supplier_id=sup_a.id, sku="SKU-BEAR-01", is_primary=True, unit_cost=12.00, lead_time_days=3))
        db.add(SupplierSKUMapping(supplier_id=sup_b.id, sku="SKU-BEAR-01", is_primary=False, unit_cost=14.00, lead_time_days=7))
        db.add(SupplierSKUMapping(supplier_id=sup_b.id, sku="SKU-PUMP-02", is_primary=True, unit_cost=18.00, lead_time_days=5))
        db.add(SupplierSKUMapping(supplier_id=sup_a.id, sku="SKU-PUMP-02", is_primary=False, unit_cost=20.00, lead_time_days=4))
        db.add(SupplierSKUMapping(supplier_id=sup_c.id, sku="SKU-COAT-03", is_primary=True, unit_cost=8.00, lead_time_days=14))
        db.add(SupplierSKUMapping(supplier_id=sup_a.id, sku="SKU-COAT-03", is_primary=False, unit_cost=15.00, lead_time_days=5))
        db.add(SupplierSKUMapping(supplier_id=sup_a.id, sku="SKU-SWAP-02", is_primary=True, unit_cost=10.00, lead_time_days=3))
        db.flush()

    for demo_ord in (ord1, ord2, ord3):
        assess_order_risk(demo_ord.id, db)

    db.commit()


def get_db():
    """FastAPI dependency for database sessions."""
    db: Session = SessionLocal()
    try:
        yield db
    finally:
        db.close()
