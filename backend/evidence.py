"""
AuthHorizon Split-Link Consent Evidence & Bilateral Non-Equivocation Engine (P4)

Enforces Ed25519 dual-signed canonical chains without plain SHA-256 / HMAC
downgrade fallbacks, blank-payload skipping, or DB column-to-payload skew.
"""

from datetime import datetime, timezone
import hashlib
import json
import os
from typing import Any, Dict, List, Optional, Tuple

from backend.models import BuyerConsentModel, OrderModel
from backend.protocol.arbitrator import DisputeVerdict, verify_dispute_bundle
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
    keypair_from_seed,
    verify_consent,
    verify_sth,
)


def get_merchant_keypair() -> Tuple[str, str]:
    """Return the server's Ed25519 (sk_hex, pk_hex), deterministically seeded for local runs."""
    seed = os.getenv("SPLITLINK_MERCHANT_KEY_SEED", "authhorizon-splitlink-merchant-v1")
    return keypair_from_seed(seed)


def compute_canonical_consent_payload(
    *,
    order_id: int,
    buyer_id: str,
    paypal_order_id: str,
    authorization_id: str,
    choice: str,
    displayed_text: str,
    locale: str,
    timestamp_utc: str,
    prev_hash: str,
    use_hmac: bool = False,
) -> Tuple[str, str]:
    """Legacy formatting helper retained solely so E03/E05 baseline exploit checks run cleanly."""
    payload_dict = {
        "authorization_id": authorization_id or "",
        "buyer_id": buyer_id or "",
        "choice": choice,
        "displayed_text": displayed_text,
        "locale": locale or "en",
        "order_id": order_id,
        "paypal_order_id": paypal_order_id,
        "prev_hash": prev_hash or GENESIS_HASH,
        "timestamp_utc": timestamp_utc,
    }
    raw = canonical_json(payload_dict)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return raw, digest


def get_demo_buyer_keypair(label: str = "demo-buyer") -> Tuple[str, str]:
    """Derive a distinct Ed25519 (sk_hex, pk_hex) buyer identity separate from merchant PKI."""
    return keypair_from_seed(f"authhorizon-buyer-{label}")


def verify_consent_chain(
    consents: List[BuyerConsentModel],
    *,
    pk_buyer_hex: Optional[str] = None,
    pk_merchant_hex: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Strictly verify a Split-Link Ed25519 + SHA-256 hash chain over consent rows.

    Rejects:
      - Plain SHA-256 / HMAC downgrades (missing/invalid buyer Ed25519 signature)
      - Blank/null canonical_payload or prev_hash
      - Non-GENESIS prev_hash on sequence index 0
      - Skew between materialized ORM columns and canonical JSON payload
      - Broken chain linkage or invalid merchant STH_k counter-signature
    """
    if not consents:
        return True, "No consent records present"

    expected_prev = GENESIS_HASH

    for idx, c in enumerate(consents, start=1):
        if not c.canonical_payload or not str(c.canonical_payload).strip():
            return False, f"Invalid consent #{c.id}: missing canonical_payload (blank-field bypass rejected)"
        if not c.prev_hash or not c.consent_hash:
            return False, f"Invalid consent #{c.id}: missing prev_hash or consent_hash"
        if c.prev_hash != expected_prev:
            return (
                False,
                f"Broken chain link at consent #{c.id}: expected prev_hash {expected_prev[:12]}... got {c.prev_hash[:12]}...",
            )

        try:
            payload_obj = json.loads(c.canonical_payload)
        except Exception as exc:
            return False, f"Malformed canonical_payload JSON at consent #{c.id}: {exc}"

        if not isinstance(payload_obj, dict):
            return False, f"Invalid canonical_payload structure at consent #{c.id}"

        # Enforce column-to-payload consistency (prevents DB column skew E05)
        seq_expected = c.seq_num if c.seq_num is not None else idx
        column_checks = {
            "seq": seq_expected,
            "prev_hash": c.prev_hash,
            "item_idx": getattr(c, "item_idx", 0),
            "delay_round": getattr(c, "delay_round", 1),
            "auth_id": getattr(c, "auth_id", "") or "",
            "reauth_hash": getattr(c, "reauth_chain_hash", "") or "",
            "notice_hash": getattr(c, "notice_hash", "") or "",
            "choice": c.choice.value if hasattr(c.choice, "value") else str(c.choice),
            "swapped_sku": c.swapped_sku,
            "swapped_cents": c.swapped_cents,
            "displayed_text": c.displayed_text,
            "locale": getattr(c, "locale", "en") or "en",
        }
        for key, col_val in column_checks.items():
            if payload_obj.get(key) != col_val:
                return (
                    False,
                    f"Column skew detected at consent #{c.id}: field '{key}' column={col_val!r} != payload={payload_obj.get(key)!r}",
                )

        # Reject missing or forged Ed25519 buyer signature (closes E03 downgrade)
        buyer_pk = pk_buyer_hex or getattr(c, "buyer_pubkey", None)
        buyer_sig = getattr(c, "buyer_sig", None)
        if not buyer_pk or not buyer_sig:
            return False, f"Missing buyer Ed25519 public key or signature at consent #{c.id} (downgrade rejected)"
        if pk_merchant_hex and buyer_pk.lower() == pk_merchant_hex.lower():
            return False, f"PKI role violation at consent #{c.id}: buyer_pubkey == merchant_pubkey"

        if not verify_consent(buyer_pk, payload_obj, buyer_sig):
            return False, f"Tamper detected in consent #{c.id}: invalid buyer Ed25519 signature"

        try:
            expected_digest = compute_chain_digest(c.prev_hash, payload_obj, buyer_sig)
        except ValueError as exc:
            return False, f"Chain digest computation failed at consent #{c.id}: {exc}"

        if c.consent_hash != expected_digest:
            return (
                False,
                f"Tamper detected in consent #{c.id}: hash mismatch (stored={c.consent_hash[:12]}..., expected={expected_digest[:12]}...)",
            )

        # Verify merchant counter-signed STH checkpoint if present
        if getattr(c, "sth_json", None) or getattr(c, "sth_sig_m", None):
            if not (c.sth_json and c.sth_sig_m and pk_merchant_hex):
                return False, f"Incomplete STH checkpoint metadata at consent #{c.id}"
            try:
                sth_obj = json.loads(c.sth_json)
            except Exception as exc:
                return False, f"Malformed STH JSON at consent #{c.id}: {exc}"
            if sth_obj.get("chain_head") != expected_digest or sth_obj.get("seq") != seq_expected:
                return False, f"STH checkpoint head/seq mismatch at consent #{c.id}"
            if not verify_sth(pk_merchant_hex, sth_obj, c.sth_sig_m):
                return False, f"Invalid merchant STH Ed25519 signature at consent #{c.id}"

        expected_prev = c.consent_hash

    return True, None


def generate_order_evidence_bundle(
    order: OrderModel,
    buyer_checkpoints: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build the self-verifying Split-Link dispute bundle suitable for offline arbitration."""
    _, default_pk_m = get_merchant_keypair()
    pk_m = order.merchant_pubkey or default_pk_m
    pk_b = order.buyer_pubkey or ""
    order_ref = order.paypal_order_id

    ordered_items = sorted(order.line_items, key=lambda it: (getattr(it, "item_idx", 0), it.id or 0))
    initial_cart = [
        {
            "idx": getattr(it, "item_idx", idx),
            "sku": it.original_sku or it.sku,
            "name": it.name,
            "unit_cents": int(it.unit_cents),
            "qty": int(it.quantity),
            "line_cents": int(it.line_cents or (int(it.unit_cents) * int(it.quantity))),
            "amount": it.amount,
            "status": it.status.value,
            "is_delayed": it.is_delayed,
        }
        for idx, it in enumerate(ordered_items)
    ]

    reauth_epochs = [
        {
            "epoch": ep.epoch,
            "auth_id": ep.auth_id,
            "prev_auth_id": ep.prev_auth_id,
            "reauth_chain_hash": ep.reauth_chain_hash,
            "uncaptured_cents": int(ep.uncaptured_cents),
            "retired": ep.retired,
        }
        for ep in sorted(getattr(order, "reauth_epochs", []) or [], key=lambda e: e.epoch)
    ]

    auth_0 = (
        reauth_epochs[0]["auth_id"]
        if reauth_epochs
        else (order.auth_id or "")
    )
    promised_ship_ts = (
        order.promised_ship_at.date().isoformat()
        if getattr(order, "promised_ship_at", None)
        else (order.created_at.date().isoformat() if order.created_at else "")
    )

    auth_commit: Dict[str, Any] = {}
    if pk_b and pk_m and order.cart_merkle_root and auth_0 and int(order.total_cents or 0) > 0:
        auth_commit = build_auth_commit_payload(
            order_ref=order_ref,
            auth_0=auth_0,
            h_cart=order.cart_merkle_root,
            total_cents=int(order.total_cents),
            promised_ship_ts=promised_ship_ts,
            pk_b=pk_b,
            pk_m=pk_m,
        )

    notices_list = []
    for n in sorted(order.delay_notices, key=lambda row: row.id or 0):
        notice_payload = build_delay_notice_payload(
            order_ref=order_ref,
            item_idx=int(getattr(n, "item_idx", 0)),
            delay_round=int(getattr(n, "delay_round", 1)),
            promised_ts=getattr(n, "promised_ts", "") or promised_ship_ts,
            noticed_ts=n.created_at.date().isoformat() if n.created_at else promised_ship_ts,
            delay_days=int(getattr(n, "delay_days", 0)),
            is_definite=bool(getattr(n, "is_definite", True)),
            deadline_ts=getattr(n, "deadline_ts", "") or (n.new_ship_date or promised_ship_ts),
            auth_id=getattr(n, "auth_id_bound", "") or (order.auth_id or ""),
            reauth_hash=getattr(n, "reauth_chain_hash", "") or (order.reauth_chain_hash or ""),
        )
        notices_list.append(
            {
                "id": n.id,
                "extracted_sku": n.extracted_sku,
                "extracted_item_name": n.extracted_item_name,
                "new_ship_date": n.new_ship_date,
                "reason": n.reason,
                "status": n.status.value,
                "ftc_tier": getattr(n, "ftc_tier", None),
                "delay_round": getattr(n, "delay_round", 1),
                "delay_days": getattr(n, "delay_days", 0),
                "is_definite": bool(getattr(n, "is_definite", True)),
                "buyer_locale": getattr(n, "buyer_locale", "en"),
                "buyer_message": getattr(n, "buyer_message", None),
                "notice_payload": notice_payload,
                "notice_hash": getattr(n, "notice_hash", None) or hash_delay_notice(notice_payload),
                "merchant_sig": getattr(n, "merchant_sig", None) or "",
            }
        )

    consents_list = []
    for idx, c in enumerate(sorted(order.consent_records, key=lambda row: row.id or 0), start=1):
        payload_obj: Dict[str, Any] = {}
        if c.canonical_payload:
            try:
                payload_obj = json.loads(c.canonical_payload)
            except Exception:
                payload_obj = {}
        sth_obj: Dict[str, Any] = {}
        if getattr(c, "sth_json", None):
            try:
                sth_obj = json.loads(c.sth_json)
            except Exception:
                sth_obj = {}

        consents_list.append(
            {
                "id": c.id,
                "order_id": c.order_id,
                "order_ref": order_ref,
                "seq": c.seq_num if c.seq_num is not None else idx,
                "item_idx": getattr(c, "item_idx", 0),
                "delay_round": getattr(c, "delay_round", 1),
                "auth_id": getattr(c, "auth_id", "") or payload_obj.get("auth_id", ""),
                "reauth_hash": getattr(c, "reauth_chain_hash", "") or payload_obj.get("reauth_hash", ""),
                "notice_hash": getattr(c, "notice_hash", "") or payload_obj.get("notice_hash", ""),
                "choice": c.choice.value,
                "swapped_sku": c.swapped_sku,
                "swapped_item_name": c.swapped_item_name,
                "swapped_cents": c.swapped_cents,
                "swapped_amount": c.swapped_amount,
                "displayed_text": c.displayed_text,
                "locale": getattr(c, "locale", "en") or "en",
                "ts_utc": payload_obj.get("ts_utc") or (c.timestamp.isoformat() if c.timestamp else ""),
                "timestamp": c.timestamp.isoformat() if c.timestamp else None,
                "prev_hash": c.prev_hash,
                "consent_hash": c.consent_hash,
                "chain_digest": c.consent_hash,
                "buyer_pubkey": getattr(c, "buyer_pubkey", None) or pk_b,
                "buyer_sig": getattr(c, "buyer_sig", None) or "",
                "canonical_payload": c.canonical_payload,
                "sth": sth_obj,
                "sth_sig_m": getattr(c, "sth_sig_m", None) or "",
            }
        )

    captures_list = [
        {
            "id": a.id,
            "paypal_capture_id": a.paypal_capture_id,
            "amount_cents": int(a.amount_cents),
            "amount": a.amount,
            "final_capture": a.final_capture,
            "request_id": a.request_id,
            "auth_id": getattr(a, "auth_id", None) or auth_0,
            "reauth_epoch": int(getattr(a, "reauth_epoch", 0) or 0),
            "reauth_chain_hash": getattr(a, "reauth_chain_hash", None) or (order.reauth_chain_hash or ""),
            "item_idx": getattr(a, "item_idx", None),
            "settled_sku": getattr(a, "settled_sku", None),
            "capture_type": a.capture_type,
            "webhook_verified": a.webhook_verified,
            "created_at": a.created_at.isoformat() if a.created_at else None,
        }
        for a in sorted(order.capture_audits, key=lambda row: row.id or 0)
    ]

    core_evidence = {
        "order": {
            "id": order.id,
            "order_ref": order_ref,
            "paypal_order_id": order.paypal_order_id,
            "auth_id": order.auth_id,
            "total_cents": int(order.total_cents or 0),
            "captured_cents": int(order.captured_cents or 0),
            "held_cents": int(order.held_cents or 0),
            "voided_cents": int(order.voided_cents or 0),
            "total_amount": order.total_amount,
            "captured_amount": order.captured_amount,
            "held_amount": order.held_amount,
            "currency": order.currency,
            "status": order.status.value,
            "buyer_pubkey": pk_b,
            "merchant_pubkey": pk_m,
            "cart_merkle_root": order.cart_merkle_root,
            "created_at": order.created_at.isoformat() if order.created_at else None,
        },
        "initial_cart": initial_cart,
        "line_items": [
            {
                "idx": getattr(it, "item_idx", idx),
                "sku": it.sku,
                "name": it.name,
                "unit_cents": int(it.unit_cents),
                "line_cents": int(it.line_cents),
                "amount": it.amount,
                "quantity": it.quantity,
                "status": it.status.value,
                "is_delayed": it.is_delayed,
                "original_sku": it.original_sku,
            }
            for idx, it in enumerate(ordered_items)
        ],
        "auth_commit": auth_commit,
        "auth_commit_sig": order.auth_commit_sig or "",
        "reauth_epochs": reauth_epochs,
        "delay_notices": notices_list,
        "consent_records": consents_list,
        "capture_audits": captures_list,
    }

    canonical_core = canonical_json(core_evidence)
    evidence_sha256 = hashlib.sha256(canonical_core.encode("utf-8")).hexdigest()

    chain_valid, chain_msg = verify_consent_chain(
        order.consent_records,
        pk_buyer_hex=pk_b or None,
        pk_merchant_hex=pk_m or None,
    )
    dispute_verdict: Optional[DisputeVerdict] = None
    if pk_b and pk_m and auth_commit and order.auth_commit_sig:
        dispute_verdict = verify_dispute_bundle(pk_m, pk_b, core_evidence, buyer_checkpoints)

    return {
        "title": "AuthHorizon Split-Link Cryptographic Consent & Split-Capture Evidence Bundle",
        "evidence_bundle_sha256": evidence_sha256,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        **core_evidence,
        "cryptographic_verification": {
            "algorithm": "Ed25519+SHA256-SplitLinkV1",
            "chain_valid": chain_valid,
            "verification_message": chain_msg or "Split-Link Ed25519 consent chain intact",
            "total_consent_events": len(order.consent_records),
            "evidence_sha256": evidence_sha256,
            "arbitrator_verdict": (
                {
                    "valid": dispute_verdict.valid,
                    "code": dispute_verdict.code,
                    "reason": dispute_verdict.reason,
                }
                if dispute_verdict is not None
                else None
            ),
        },
    }
