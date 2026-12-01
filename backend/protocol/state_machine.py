"""Split-Link finite state machine, authoritative swap catalog, and FTC 16 CFR Part 435 rules."""

from datetime import date
from typing import Dict, Tuple

FTC_TIER_1_OPT_OUT = "OPT_OUT_ELIGIBLE"
FTC_TIER_2_OPT_IN = "OPT_IN_MANDATORY"

ORDER_TERMINAL_STATES = frozenset({"COMPLETED", "VOIDED"})
ITEM_TERMINAL_STATES = frozenset({"SHIPPED", "CANCELLED"})

ORDER_TRANSITIONS: Dict[str, frozenset[str]] = {
    "CREATED": frozenset({"APPROVED", "AUTHORIZED", "VOIDED"}),
    "APPROVED": frozenset({"AUTHORIZED", "VOIDED"}),
    "AUTHORIZED": frozenset({"PARTIALLY_CAPTURED", "COMPLETED", "VOIDED"}),
    "PARTIALLY_CAPTURED": frozenset({"COMPLETED", "VOIDED"}),
    "COMPLETED": frozenset(),
    "VOIDED": frozenset(),
}

AUTHORITATIVE_SWAP_CATALOG_CENTS: Dict[str, Dict[str, object]] = {
    "SKU-SWAP-01": {"name": "Standard Sealant Replacement Kit", "cents": 2500},
    "SKU-SWAP-02": {"name": "Alternative Ceramic Coating Set", "cents": 2800},
}


def validate_order_transition(current_status: str, target_status: str) -> None:
    """Enforce acyclic Split-Link order state transitions; terminal states allow no outgoing edges."""
    allowed = ORDER_TRANSITIONS.get(current_status)
    if allowed is None:
        raise ValueError(f"Unknown order state: {current_status!r}")
    if target_status not in allowed:
        raise ValueError(
            f"Illegal order state transition: {current_status} -> {target_status}"
        )


def classify_ftc_tier(delay_round: int, delay_days: int, is_definite: bool) -> str:
    """Classify delay notice under FTC 16 CFR Part 435 two-tier consent rules.

    Tier 1 (OPT_OUT_ELIGIBLE): initial delay round (round=1), definite date, 1..30 days.
    Tier 2 (OPT_IN_MANDATORY): indefinite delay, >30 days, or secondary round (>=2).
    """
    if delay_round < 1:
        raise ValueError(f"delay_round must be >= 1, got {delay_round}")
    if delay_days < 0:
        raise ValueError(f"delay_days must be non-negative, got {delay_days}")
    if delay_round == 1 and is_definite and 1 <= delay_days <= 30:
        return FTC_TIER_1_OPT_OUT
    return FTC_TIER_2_OPT_IN


def validate_notice_dispatch(
    *,
    order_status: str,
    item_status: str,
    delay_round: int,
    noticed_date: date,
    promised_date: date,
    deadline_date: date,
) -> None:
    """Enforce non-terminal order/item guard (Z3 invariant) and notice date ordering."""
    if order_status in ORDER_TERMINAL_STATES:
        raise ValueError(
            f"Cannot dispatch delay notice on terminal order status '{order_status}'"
        )
    if item_status in ITEM_TERMINAL_STATES:
        raise ValueError(
            f"Cannot dispatch delay notice on terminal item status '{item_status}'"
        )
    if delay_round < 1:
        raise ValueError(f"delay_round must be >= 1, got {delay_round}")
    if noticed_date > promised_date:
        raise ValueError(
            f"Notice sent late ({noticed_date.isoformat()} > promised {promised_date.isoformat()})"
        )
    if deadline_date <= noticed_date:
        raise ValueError("Consent deadline must strictly follow notice dispatch date")


def validate_swap_choice(swapped_sku: str, delayed_item_cents: int) -> Tuple[str, int]:
    """Resolve replacement SKU strictly from authoritative catalog without price overshoot."""
    entry = AUTHORITATIVE_SWAP_CATALOG_CENTS.get(swapped_sku)
    if entry is None:
        raise ValueError(f"Uncatalogued swap SKU rejected: {swapped_sku!r}")
    swap_cents = int(entry["cents"])  # type: ignore[arg-type]
    if swap_cents <= 0 or swap_cents > delayed_item_cents:
        raise ValueError(
            f"Swap price {swap_cents}c out of allowed item balance bounds (1..{delayed_item_cents}c)"
        )
    return str(entry["name"]), swap_cents


def can_opt_out_continue(
    *,
    delay_round: int,
    delay_days: int,
    is_definite: bool,
    now_date: date,
    deadline_date: date,
) -> Tuple[bool, str]:
    """Determine if silent deadline expiration validly authorizes hold continuation (Tier 1 only)."""
    tier = classify_ftc_tier(delay_round, delay_days, is_definite)
    if tier != FTC_TIER_1_OPT_OUT:
        return False, "TIER2_SILENCE_FORCES_VOID"
    if now_date < deadline_date:
        return False, "DEADLINE_NOT_REACHED"
    return True, "TIER1_OPT_OUT_EXPIRED"
