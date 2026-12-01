"""
Split-Phase Gateway Coordinator (`GatewayIntent` Durable Outbox + Short SQLite Locks)

Separates DB reservation/validation (Phase A), external gateway RPC + reconciler
verification without holding SQLite write locks (Phase B), and atomic settlement
(Phase C). Also exposes an explicit `coarse_blocking` mode strictly for Day 6
latency/contention ablation benchmarks.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional
import uuid

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.models import GatewayIntentModel, GatewayIntentState, OrderModel
from backend.protocol.merkle import canonical_json
from backend.protocol.money import assert_monetary_conservation


class IntentConflictError(Exception):
    """Raised when an order already has an active PENDING/UNKNOWN intent or conflicting payload."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@contextmanager
def short_immediate_tx(
    db: Session,
    on_lock_release: Optional[Callable[[float], None]] = None,
) -> Iterator[Session]:
    """Acquire SQLite BEGIN IMMEDIATE briefly and commit/rollback cleanly."""
    if db.in_transaction():
        db.commit()
    bind = db.get_bind()
    is_sqlite = bind is not None and bind.dialect.name == "sqlite"
    if is_sqlite:
        db.execute(text("BEGIN IMMEDIATE"))
    t_acquired = time.perf_counter()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        if on_lock_release is not None:
            on_lock_release((time.perf_counter() - t_acquired) * 1000.0)


def compute_intent_payload_hash(action: str, params: Dict[str, Any]) -> str:
    """Hash canonical action + parameters to detect conflicting PayPal-Request-Id reuse."""
    import hashlib

    return hashlib.sha256(
        canonical_json({"action": action, "params": params}).encode("utf-8")
    ).hexdigest()


class SplitPhaseCoordinator:
    """Coordinates crash-safe split-phase execution around external gateway calls."""

    def __init__(self, session_factory: Callable[[], Session], locking_mode: str = "split_phase") -> None:
        if locking_mode not in ("split_phase", "coarse_blocking"):
            raise ValueError(f"Unsupported locking_mode: {locking_mode!r}")
        self.session_factory = session_factory
        self.locking_mode = locking_mode
        self._sample_lock = threading.Lock()
        self.lock_hold_samples_ms: List[float] = []

    def _record_lock_hold(self, elapsed_ms: float) -> None:
        with self._sample_lock:
            self.lock_hold_samples_ms.append(round(elapsed_ms, 3))

    def reserve_intent(
        self,
        *,
        order_id: int,
        action: str,
        amount_cents: int,
        params: Dict[str, Any],
        idempotency_key: str,
        validate_fn: Callable[[Session, OrderModel], Any],
    ) -> GatewayIntentModel:
        """Phase A: Acquire short BEGIN IMMEDIATE lock, validate invariants, and reserve PENDING intent."""
        payload_hash = compute_intent_payload_hash(action, params)
        if self.locking_mode == "coarse_blocking":
            deferred = GatewayIntentModel(
                intent_id=f"INT-{uuid.uuid4().hex[:16].upper()}",
                order_id=order_id,
                action=action,
                amount_cents=int(amount_cents),
                payload_sha256=payload_hash,
                idempotency_key=idempotency_key,
                state=GatewayIntentState.PENDING,
            )
            object.__setattr__(deferred, "_coarse_validate_fn", validate_fn)
            return deferred

        with self.session_factory() as db:
            with short_immediate_tx(db, self._record_lock_hold):
                intent = self._create_intent_in_tx(
                    db=db,
                    order_id=order_id,
                    action=action,
                    amount_cents=amount_cents,
                    payload_hash=payload_hash,
                    idempotency_key=idempotency_key,
                    validate_fn=validate_fn,
                )
                db.expunge(intent)
                return intent

    def _create_intent_in_tx(
        self,
        *,
        db: Session,
        order_id: int,
        action: str,
        amount_cents: int,
        payload_hash: str,
        idempotency_key: str,
        validate_fn: Optional[Callable[[Session, OrderModel], Any]],
    ) -> GatewayIntentModel:
        order = db.query(OrderModel).filter(OrderModel.id == order_id).first()
        if not order:
            raise IntentConflictError(404, "Order not found")

        existing_key = (
            db.query(GatewayIntentModel)
            .filter(GatewayIntentModel.idempotency_key == idempotency_key)
            .first()
        )
        if existing_key:
            if existing_key.payload_sha256 != payload_hash:
                raise IntentConflictError(
                    409,
                    f"Idempotency key '{idempotency_key}' reused with conflicting payload",
                )
            if existing_key.state == GatewayIntentState.SETTLED:
                db.expunge(existing_key)
                return existing_key
            raise IntentConflictError(
                409,
                f"Existing intent {existing_key.intent_id} already in state {existing_key.state.value}",
            )

        in_flight = (
            db.query(GatewayIntentModel)
            .filter(
                GatewayIntentModel.order_id == order_id,
                GatewayIntentModel.state.in_(
                    [GatewayIntentState.PENDING, GatewayIntentState.UNKNOWN]
                ),
            )
            .first()
        )
        if in_flight:
            raise IntentConflictError(
                409,
                f"Order {order_id} locked by unresolved gateway intent {in_flight.intent_id} ({in_flight.state.value})",
            )

        resolved_cents = validate_fn(db, order) if validate_fn is not None else None
        final_amount_cents = int(amount_cents if resolved_cents is None else resolved_cents)

        intent = GatewayIntentModel(
            intent_id=f"INT-{uuid.uuid4().hex[:16].upper()}",
            order_id=order_id,
            action=action,
            amount_cents=final_amount_cents,
            payload_sha256=payload_hash,
            idempotency_key=idempotency_key,
            state=GatewayIntentState.PENDING,
        )
        db.add(intent)
        db.flush()
        return intent

    def execute_phase_b_and_settle(
        self,
        *,
        intent: GatewayIntentModel,
        gateway_fn: Callable[[], Dict[str, Any]],
        settle_fn: Callable[[Session, OrderModel, GatewayIntentModel, Dict[str, Any]], Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Execute gateway RPC without DB write locks (split_phase) then settle atomically in Phase C."""
        if intent.state == GatewayIntentState.SETTLED:
            with self.session_factory() as db:
                order = db.query(OrderModel).filter(OrderModel.id == intent.order_id).first()
                return {
                    "idempotent_replay": True,
                    "intent_id": intent.intent_id,
                    "paypal_resource_id": intent.paypal_resource_id,
                    "order_status": order.status.value if order else None,
                }

        if self.locking_mode == "coarse_blocking":
            return self._execute_coarse_blocking(intent=intent, gateway_fn=gateway_fn, settle_fn=settle_fn)

        # Phase B: No SQLite transaction or write lock held during external RPC
        try:
            rpc_result = gateway_fn()
        except TimeoutError as exc:
            self._mark_intent_state(intent.intent_id, GatewayIntentState.UNKNOWN, str(exc))
            raise IntentConflictError(
                504,
                f"Gateway timeout; intent {intent.intent_id} marked UNKNOWN for recovery: {exc}",
            ) from exc
        except Exception as exc:
            self._mark_intent_state(intent.intent_id, GatewayIntentState.ABORTED, str(exc))
            raise IntentConflictError(502, f"Gateway/reconciliation failed closed: {exc}") from exc

        # Phase C: Short BEGIN IMMEDIATE commit applying monetary deltas + conservation invariant
        with self.session_factory() as db:
            with short_immediate_tx(db, self._record_lock_hold):
                locked_intent = (
                    db.query(GatewayIntentModel)
                    .filter(GatewayIntentModel.intent_id == intent.intent_id)
                    .first()
                )
                order = db.query(OrderModel).filter(OrderModel.id == intent.order_id).first()
                if not locked_intent or not order:
                    raise IntentConflictError(404, "Order or intent vanished before Phase C")

                response = settle_fn(db, order, locked_intent, rpc_result)
                assert_monetary_conservation(
                    int(order.total_cents),
                    int(order.captured_cents),
                    int(order.held_cents),
                    int(order.voided_cents),
                )
                locked_intent.state = GatewayIntentState.SETTLED
                locked_intent.paypal_resource_id = str(
                    rpc_result.get("resource_id") or rpc_result.get("id") or ""
                )
                locked_intent.updated_at = datetime.now(timezone.utc)
                return response

    def _execute_coarse_blocking(
        self,
        *,
        intent: GatewayIntentModel,
        gateway_fn: Callable[[], Dict[str, Any]],
        settle_fn: Callable[[Session, OrderModel, GatewayIntentModel, Dict[str, Any]], Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Coarse single-lock ablation mode holding BEGIN IMMEDIATE across validation, external RPC, and commit."""
        with self.session_factory() as db:
            with short_immediate_tx(db, self._record_lock_hold):
                validate_fn = getattr(intent, "_coarse_validate_fn", None)
                locked_intent = self._create_intent_in_tx(
                    db=db,
                    order_id=intent.order_id,
                    action=intent.action,
                    amount_cents=intent.amount_cents,
                    payload_hash=intent.payload_sha256,
                    idempotency_key=intent.idempotency_key,
                    validate_fn=validate_fn,
                )
                order = db.query(OrderModel).filter(OrderModel.id == intent.order_id).first()
                try:
                    rpc_result = gateway_fn()
                except TimeoutError as exc:
                    locked_intent.state = GatewayIntentState.UNKNOWN
                    locked_intent.error_message = str(exc)
                    raise IntentConflictError(504, str(exc)) from exc
                except Exception as exc:
                    locked_intent.state = GatewayIntentState.ABORTED
                    locked_intent.error_message = str(exc)
                    raise IntentConflictError(502, str(exc)) from exc

                response = settle_fn(db, order, locked_intent, rpc_result)
                assert_monetary_conservation(
                    int(order.total_cents),
                    int(order.captured_cents),
                    int(order.held_cents),
                    int(order.voided_cents),
                )
                locked_intent.state = GatewayIntentState.SETTLED
                locked_intent.paypal_resource_id = str(
                    rpc_result.get("resource_id") or rpc_result.get("id") or ""
                )
                locked_intent.updated_at = datetime.now(timezone.utc)
                return response

    def _mark_intent_state(self, intent_id: str, state: GatewayIntentState, error_msg: str) -> None:
        with self.session_factory() as db:
            with short_immediate_tx(db, self._record_lock_hold):
                rec = (
                    db.query(GatewayIntentModel)
                    .filter(GatewayIntentModel.intent_id == intent_id)
                    .first()
                )
                if rec:
                    rec.state = state
                    rec.error_message = error_msg
                    rec.updated_at = datetime.now(timezone.utc)
