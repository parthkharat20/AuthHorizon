"""
AuthHorizon — Data Models & SQLite Schema (`Split-Link` Minor-Unit Ledger)
All SQLAlchemy ORM models and Pydantic validation schemas.
Monetary columns are persisted exclusively as integer minor units (`*_cents`).
"""

import enum
import hashlib
import json
from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel, Field, ValidationInfo, field_validator
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Enum as SAEnum,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, relationship

from backend.clock import get_reference_date
from backend.protocol.money import cents_to_dollars, to_cents


# ── SQLAlchemy Base ──────────────────────────────────────────────

class Base(DeclarativeBase):
    pass


# ── Enums ────────────────────────────────────────────────────────

class OrderStatus(str, enum.Enum):
    CREATED = "CREATED"
    APPROVED = "APPROVED"
    AUTHORIZED = "AUTHORIZED"
    PARTIALLY_CAPTURED = "PARTIALLY_CAPTURED"
    COMPLETED = "COMPLETED"
    VOIDED = "VOIDED"


class LineItemStatus(str, enum.Enum):
    IN_STOCK = "IN_STOCK"
    DELAYED = "DELAYED"
    SWAPPED = "SWAPPED"
    CANCELLED = "CANCELLED"
    SHIPPED = "SHIPPED"


class NoticeStatus(str, enum.Enum):
    PENDING_REVIEW = "PENDING_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class Confidence(str, enum.Enum):
    HIGH = "HIGH"
    MED = "MED"
    LOW = "LOW"


class ConsentChoice(str, enum.Enum):
    WAIT = "WAIT"
    SWAP = "SWAP"
    CANCEL = "CANCEL"


class GatewayIntentState(str, enum.Enum):
    PENDING = "PENDING"
    UNKNOWN = "UNKNOWN"
    SETTLED = "SETTLED"
    ABORTED = "ABORTED"


# ── ORM Models ───────────────────────────────────────────────────

class OrderModel(Base):
    __tablename__ = "orders"

    id = Column(Integer, primary_key=True, autoincrement=True)
    paypal_order_id = Column(String(64), unique=True, nullable=False, index=True)
    auth_id = Column(String(64), unique=True, nullable=True)

    # Canonical minor-unit ledger balances (invariant: captured + held + voided == total)
    total_cents = Column(Integer, nullable=False, default=0)
    captured_cents = Column(Integer, nullable=False, default=0)
    held_cents = Column(Integer, nullable=False, default=0)
    voided_cents = Column(Integer, nullable=False, default=0)

    # Split-Link PKI, Cart Merkle Commitment & Reauthorization Lineage
    buyer_pubkey = Column(String(64), nullable=True)
    buyer_token_hash = Column(String(64), nullable=True)
    merchant_pubkey = Column(String(64), nullable=True)
    cart_merkle_root = Column(String(64), nullable=True)
    auth_commit_sig = Column(String(128), nullable=True)
    promised_ship_at = Column(DateTime, nullable=True)
    reauth_epoch = Column(Integer, nullable=False, default=0)
    reauth_chain_hash = Column(String(64), nullable=True)

    currency = Column(String(3), nullable=False, default="USD")
    status = Column(SAEnum(OrderStatus), nullable=False, default=OrderStatus.CREATED)
    created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    auth_created_at = Column(DateTime, nullable=True)
    auth_expires_at = Column(DateTime, nullable=True)

    line_items = relationship("LineItemModel", back_populates="order", cascade="all, delete-orphan")
    delay_notices = relationship("DelayNoticeModel", back_populates="order", cascade="all, delete-orphan")
    consent_records = relationship("BuyerConsentModel", back_populates="order", cascade="all, delete-orphan")
    capture_audits = relationship("CaptureAuditModel", back_populates="order", cascade="all, delete-orphan")
    gateway_logs = relationship("GatewayEventLogModel", back_populates="order", cascade="all, delete-orphan")
    reauth_epochs = relationship("ReauthEpochModel", back_populates="order", cascade="all, delete-orphan")
    consent_capabilities = relationship("ConsentCapabilityModel", back_populates="order", cascade="all, delete-orphan")
    gateway_intents = relationship("GatewayIntentModel", back_populates="order", cascade="all, delete-orphan")

    @hybrid_property
    def total_amount(self) -> float:
        return cents_to_dollars(self.total_cents or 0)

    @total_amount.expression
    def total_amount(cls):
        return cls.total_cents / 100.0

    @total_amount.setter
    def total_amount(self, value: float) -> None:
        self.total_cents = to_cents(value)

    @hybrid_property
    def captured_amount(self) -> float:
        return cents_to_dollars(self.captured_cents or 0)

    @captured_amount.expression
    def captured_amount(cls):
        return cls.captured_cents / 100.0

    @captured_amount.setter
    def captured_amount(self, value: float) -> None:
        self.captured_cents = to_cents(value)

    @hybrid_property
    def held_amount(self) -> float:
        return cents_to_dollars(self.held_cents or 0)

    @held_amount.expression
    def held_amount(cls):
        return cls.held_cents / 100.0

    @held_amount.setter
    def held_amount(self, value: float) -> None:
        self.held_cents = to_cents(value)

    @hybrid_property
    def voided_amount(self) -> float:
        return cents_to_dollars(self.voided_cents or 0)

    @voided_amount.expression
    def voided_amount(cls):
        return cls.voided_cents / 100.0

    @voided_amount.setter
    def voided_amount(self, value: float) -> None:
        self.voided_cents = to_cents(value)


class LineItemModel(Base):
    __tablename__ = "line_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    item_idx = Column(Integer, nullable=False, default=0)
    sku = Column(String(64), nullable=False)
    name = Column(String(256), nullable=False)
    unit_cents = Column(Integer, nullable=False, default=0)
    line_cents = Column(Integer, nullable=False, default=0)
    quantity = Column(Integer, nullable=False, default=1)
    status = Column(SAEnum(LineItemStatus), nullable=False, default=LineItemStatus.IN_STOCK)
    is_delayed = Column(Boolean, nullable=False, default=False)
    original_sku = Column(String(64), nullable=True)

    order = relationship("OrderModel", back_populates="line_items")

    @hybrid_property
    def amount(self) -> float:
        return cents_to_dollars(self.unit_cents or 0)

    @amount.expression
    def amount(cls):
        return cls.unit_cents / 100.0

    @amount.setter
    def amount(self, value: float) -> None:
        cents = to_cents(value, allow_zero=False)
        self.unit_cents = cents
        qty = self.quantity if self.quantity is not None else 1
        self.line_cents = cents * qty


class DelayNoticeModel(Base):
    __tablename__ = "delay_notices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    item_idx = Column(Integer, nullable=False, default=0)
    delay_round = Column(Integer, nullable=False, default=1)
    delay_days = Column(Integer, nullable=False, default=0)
    is_definite = Column(Boolean, nullable=False, default=True)
    ftc_tier = Column(String(32), nullable=True)
    promised_ts = Column(String(32), nullable=True)
    deadline_ts = Column(String(32), nullable=True)
    auth_id_bound = Column(String(64), nullable=True)
    reauth_chain_hash = Column(String(64), nullable=True)
    notice_hash = Column(String(64), nullable=True)
    merchant_sig = Column(String(128), nullable=True)

    raw_text = Column(Text, nullable=False)
    language = Column(String(16), nullable=True)
    extracted_sku = Column(String(64), nullable=True)
    extracted_item_name = Column(String(256), nullable=True)
    new_ship_date = Column(String(32), nullable=True)
    reason = Column(Text, nullable=True)
    confidence_sku = Column(SAEnum(Confidence), nullable=True)
    confidence_date = Column(SAEnum(Confidence), nullable=True)
    confidence_reason = Column(SAEnum(Confidence), nullable=True)
    status = Column(SAEnum(NoticeStatus), nullable=False, default=NoticeStatus.PENDING_REVIEW)
    buyer_locale = Column(String(8), nullable=True, default="en")
    buyer_message = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))

    order = relationship("OrderModel", back_populates="delay_notices")


class BuyerConsentModel(Base):
    __tablename__ = "buyer_consents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    seq_num = Column(Integer, nullable=True)
    item_idx = Column(Integer, nullable=False, default=0)
    delay_round = Column(Integer, nullable=False, default=1)
    buyer_id = Column(String(64), nullable=True)
    buyer_pubkey = Column(String(64), nullable=True)
    buyer_sig = Column(String(128), nullable=True)
    auth_id = Column(String(64), nullable=True)
    reauth_chain_hash = Column(String(64), nullable=True)
    notice_hash = Column(String(64), nullable=True)
    capability_token_hash = Column(String(64), nullable=True)

    choice = Column(SAEnum(ConsentChoice), nullable=False)
    swapped_sku = Column(String(64), nullable=True)
    swapped_item_name = Column(String(256), nullable=True)
    swapped_cents = Column(Integer, nullable=True)
    displayed_text = Column(Text, nullable=False)
    locale = Column(String(8), nullable=True, default="en")
    timestamp = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    prev_hash = Column(String(64), nullable=False, default="0" * 64)
    consent_hash = Column(String(64), nullable=False)
    canonical_payload = Column(Text, nullable=False)

    sth_seq = Column(Integer, nullable=True)
    sth_json = Column(Text, nullable=True)
    sth_sig_m = Column(String(128), nullable=True)

    order = relationship("OrderModel", back_populates="consent_records")

    @hybrid_property
    def swapped_amount(self) -> Optional[float]:
        if self.swapped_cents is None:
            return None
        return cents_to_dollars(self.swapped_cents)

    @swapped_amount.expression
    def swapped_amount(cls):
        return cls.swapped_cents / 100.0

    @swapped_amount.setter
    def swapped_amount(self, value: Optional[float]) -> None:
        self.swapped_cents = None if value is None else to_cents(value, allow_zero=False)


class CaptureAuditModel(Base):
    __tablename__ = "capture_audits"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    paypal_capture_id = Column(String(64), nullable=True, unique=True)
    amount_cents = Column(Integer, nullable=False, default=0)
    currency = Column(String(3), nullable=False, default="USD")
    final_capture = Column(Boolean, nullable=False)
    request_id = Column(String(64), nullable=False, unique=True)
    auth_id = Column(String(64), nullable=True)
    reauth_epoch = Column(Integer, nullable=False, default=0)
    reauth_chain_hash = Column(String(64), nullable=True)
    item_idx = Column(Integer, nullable=True)
    settled_sku = Column(String(64), nullable=True)
    webhook_verified = Column(Boolean, nullable=False, default=False)
    webhook_verified_at = Column(DateTime, nullable=True)
    capture_type = Column(String(32), nullable=False)
    created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))

    order = relationship("OrderModel", back_populates="capture_audits")

    @hybrid_property
    def amount(self) -> float:
        return cents_to_dollars(self.amount_cents or 0)

    @amount.expression
    def amount(cls):
        return cls.amount_cents / 100.0

    @amount.setter
    def amount(self, value: float) -> None:
        self.amount_cents = to_cents(value)


class GatewayEventLogModel(Base):
    __tablename__ = "gateway_event_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    action = Column(String(32), nullable=False)
    request_id = Column(String(64), nullable=False)
    endpoint = Column(String(256), nullable=False)
    status_code = Column(Integer, nullable=False, default=200)
    reconciler_status = Column(String(16), nullable=False, default="VERIFIED")
    reconciler_message = Column(Text, nullable=True)
    paypal_resource_id = Column(String(64), nullable=True)
    payload_summary = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))

    order = relationship("OrderModel", back_populates="gateway_logs")


class ReauthEpochModel(Base):
    __tablename__ = "reauth_epochs"
    __table_args__ = (UniqueConstraint("order_id", "epoch", name="uq_order_reauth_epoch"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    epoch = Column(Integer, nullable=False)
    auth_id = Column(String(64), nullable=False, unique=True)
    prev_auth_id = Column(String(64), nullable=True)
    reauth_chain_hash = Column(String(64), nullable=False)
    uncaptured_cents = Column(Integer, nullable=False)
    retired = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))

    order = relationship("OrderModel", back_populates="reauth_epochs")


class ConsentCapabilityModel(Base):
    __tablename__ = "consent_capabilities"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    item_idx = Column(Integer, nullable=False, default=0)
    delay_round = Column(Integer, nullable=False, default=1)
    token_hash = Column(String(64), nullable=False, unique=True, index=True)
    buyer_pubkey = Column(String(64), nullable=False)
    consumed = Column(Boolean, nullable=False, default=False)
    consumed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))

    order = relationship("OrderModel", back_populates="consent_capabilities")


class GatewayIntentModel(Base):
    __tablename__ = "gateway_intents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    intent_id = Column(String(64), nullable=False, unique=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    action = Column(String(32), nullable=False)
    amount_cents = Column(Integer, nullable=False, default=0)
    payload_sha256 = Column(String(64), nullable=False)
    idempotency_key = Column(String(64), nullable=False, unique=True, index=True)
    state = Column(SAEnum(GatewayIntentState), nullable=False, default=GatewayIntentState.PENDING)
    paypal_resource_id = Column(String(64), nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    order = relationship("OrderModel", back_populates="gateway_intents")


# ── Pydantic Schemas ─────────────────────────────────────────────

class LineItemSchema(BaseModel):
    sku: str
    name: str
    amount: float = Field(gt=0)
    quantity: int = Field(default=1, ge=1)
    status: LineItemStatus = LineItemStatus.IN_STOCK

    @field_validator("amount")
    @classmethod
    def validate_exact_minor_units(cls, v: float) -> float:
        cents = to_cents(v, allow_zero=False)
        return cents_to_dollars(cents)


class OrderCreateRequest(BaseModel):
    items: list[LineItemSchema] = Field(min_length=1)
    currency: str = "USD"
    buyer_pubkey: Optional[str] = None


class OrderResponse(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    paypal_order_id: str
    auth_id: Optional[str] = None
    total_cents: int = 0
    captured_cents: int = 0
    held_cents: int = 0
    voided_cents: int = 0
    total_amount: float
    captured_amount: float = 0.0
    held_amount: float = 0.0
    currency: str
    status: OrderStatus
    items: list[LineItemSchema]
    created_at: datetime


class DelayNoticeInput(BaseModel):
    order_id: int
    raw_text: str = Field(min_length=10, max_length=5000)
    buyer_locale: Optional[str] = "en"
    is_definite: bool = True


class LocalizeMessageRequest(BaseModel):
    order_id: int
    buyer_locale: str = Field(default="en", description="Target buyer locale: en, ja, de, da")


class AIExtractionResult(BaseModel):
    """Strict schema for AI extraction output. No currency, prices, or digits in text fields."""

    item_identifier: str = Field(description="SKU or product name mentioned in the notice")
    new_ship_date: str = Field(description="Strict ISO date YYYY-MM-DD")
    reason: str = Field(description="Reason for delay, one sentence without digits, URLs, or currency terms")
    language: str = Field(description="ISO 639-1 code of notice language, e.g. 'en', 'de', 'da', 'ja'")
    confidence_item: Confidence
    confidence_date: Confidence
    confidence_reason: Confidence

    @field_validator("new_ship_date")
    @classmethod
    def validate_new_ship_date(cls, v: str, info: ValidationInfo) -> str:
        import re
        import unicodedata
        from datetime import timedelta

        s = unicodedata.normalize("NFKC", str(v).strip())

        m = re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$", s)
        if m:
            d, m_val, y = m.groups()
            s = f"{y}-{m_val.zfill(2)}-{d.zfill(2)}"
        elif re.match(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})$", s):
            y, m_val, d = re.match(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})$", s).groups()  # type: ignore[union-attr]
            s = f"{y}-{m_val.zfill(2)}-{d.zfill(2)}"

        if not re.match(r"^\d{4}-\d{2}-\d{2}$", s):
            raise ValueError(f"Safety Gate Violation: new_ship_date '{v}' must match YYYY-MM-DD format")

        try:
            parsed = datetime.strptime(s, "%Y-%m-%d").date()
        except ValueError as e:
            raise ValueError(f"Safety Gate Violation: Invalid calendar date '{s}': {e}")

        ref_date = (info.context or {}).get("reference_date") if info.context else None
        today = ref_date or get_reference_date()
        if parsed < today:
            raise ValueError(f"Safety Gate Violation: new_ship_date '{s}' is in the past (today: {today})")
        if parsed > today + timedelta(days=365):
            raise ValueError(f"Safety Gate Violation: new_ship_date '{s}' exceeds 1-year future threshold")

        return s

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, v: str) -> str:
        import re
        import unicodedata

        s = unicodedata.normalize("NFKC", str(v))
        if re.search(r"https?://|www\.", s, re.IGNORECASE):
            raise ValueError("Safety Gate Violation: reason must not contain URLs")
        for ch in s:
            cat = unicodedata.category(ch)
            if cat == "Nd":
                raise ValueError(
                    f"Safety Gate Violation: reason must not contain digits ('{ch}', category Nd). Only new_ship_date may contain digits."
                )
            if cat == "Sc":
                raise ValueError(f"Safety Gate Violation: reason must not contain currency symbol '{ch}' (category Sc)")
        currency_words = {
            "dollar", "dollars", "cent", "cents", "usd", "eur", "euro", "euros",
            "pound", "pounds", "gbp", "yen", "jpy", "krone", "kroner", "dkk",
            "buck", "bucks", "cash", "refund", "charge", "payment", "price", "fee",
            "pfennig", "pfennige", "kronen", "geld", "erstattung", "rückerstattung", "zahlung", "gebühr", "kosten",
            "øre", "betaling", "refusion", "omkostning",
            "円", "ドル", "ユーロ", "ポンド", "セント", "通貨", "金額", "返金", "支払い", "価格", "費用",
        }
        words = set(re.findall(r"\b[a-zæøåäöüß]+\b", s.lower()))
        found = words.intersection(currency_words)
        if found:
            raise ValueError(f"Safety Gate Violation: reason must not contain currency terms: {sorted(list(found))}")
        for ja in {"円", "ドル", "ユーロ", "ポンド", "セント", "返金", "支払い", "価格", "費用"}:
            if ja in s:
                raise ValueError(f"Safety Gate Violation: reason must not contain Japanese currency term '{ja}'")
        return s

    @field_validator("item_identifier")
    @classmethod
    def validate_item_identifier(cls, v: str) -> str:
        import re
        import unicodedata

        s = unicodedata.normalize("NFKC", str(v))
        for ch in s:
            if unicodedata.category(ch) == "Sc":
                raise ValueError(f"Safety Gate Violation: item_identifier must not contain currency symbol '{ch}'")
        currency_words = {"dollar", "dollars", "usd", "eur", "euro", "gbp", "yen", "krone", "kroner", "cash", "refund"}
        words = set(re.findall(r"\b[a-zæøåäöüß]+\b", s.lower()))
        if words.intersection(currency_words):
            raise ValueError("Safety Gate Violation: item_identifier must not contain currency terms")
        return s


class ConsentSubmitRequest(BaseModel):
    order_id: int
    choice: ConsentChoice
    swapped_sku: Optional[str] = None
    locale: Optional[str] = "en"
    capability_token: Optional[str] = None
    buyer_signature: Optional[str] = None
    buyer_pubkey: Optional[str] = None
    timestamp_utc: Optional[str] = None

    @field_validator("swapped_sku")
    @classmethod
    def swap_requires_sku(cls, v, info):
        if info.data.get("choice") == ConsentChoice.SWAP and not v:
            raise ValueError("swapped_sku is required when choice is SWAP")
        return v


class WebhookVerificationRequest(BaseModel):
    auth_algo: str
    cert_url: str
    transmission_id: str
    transmission_sig: str
    transmission_time: str
    webhook_id: str
    webhook_event: dict


def compute_consent_hash(displayed_text: str, choice: str, timestamp: str) -> str:
    """SHA-256 hash binding the exact text shown to the buyer with their choice and timestamp."""
    payload = json.dumps(
        {
            "displayed_text": displayed_text,
            "choice": choice,
            "timestamp": timestamp,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
