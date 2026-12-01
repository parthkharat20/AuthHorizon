"""Zero-trust offline dispute arbitrator for Split-Link bundles and bilateral STH_k checkpoints."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from backend.protocol.merkle import build_cart_merkle_tree
from backend.protocol.money import assert_monetary_conservation
from backend.protocol.receipts import (
    GENESIS_HASH,
    build_consent_payload,
    compute_chain_digest,
    compute_reauth_genesis,
    compute_reauth_next,
    hash_delay_notice,
    verify_auth_commit,
    verify_consent,
    verify_delay_notice,
    verify_sth,
)
from backend.protocol.state_machine import FTC_TIER_2_OPT_IN, classify_ftc_tier


@dataclass(frozen=True)
class DisputeVerdict:
    """Deterministic outcome produced by the offline Split-Link dispute arbitrator."""

    valid: bool
    code: str
    reason: str
    checked_consents: int = 0
    verified_checkpoints: int = 0
    details: Dict[str, Any] = field(default_factory=dict)


def _fail(
    code: str,
    reason: str,
    *,
    checked_consents: int = 0,
    verified_checkpoints: int = 0,
    details: Optional[Dict[str, Any]] = None,
) -> DisputeVerdict:
    return DisputeVerdict(
        valid=False,
        code=code,
        reason=reason,
        checked_consents=checked_consents,
        verified_checkpoints=verified_checkpoints,
        details=details or {},
    )


def verify_dispute_bundle(
    pk_merchant_hex: str,
    pk_buyer_hex: str,
    bundle: Dict[str, Any],
    buyer_checkpoints: Optional[Sequence[Dict[str, Any]]] = None,
) -> DisputeVerdict:
    """Verify full Split-Link dispute bundle offline using only public keys and buyer STH_k."""
    if not pk_merchant_hex or not pk_buyer_hex:
        return _fail("MISSING_PUBLIC_KEYS", "Both merchant and buyer Ed25519 public keys are required")
    if pk_merchant_hex.lower() == pk_buyer_hex.lower():
        return _fail("PKI_KEY_CONFUSION", "Merchant and buyer public keys must belong to distinct domains")

    order = bundle.get("order", {})
    cart_items = bundle.get("initial_cart") or []
    auth_commit = bundle.get("auth_commit") or {}
    auth_commit_sig = bundle.get("auth_commit_sig", "")
    reauth_epochs = bundle.get("reauth_epochs") or []
    notices = bundle.get("delay_notices") or []
    consents = bundle.get("consent_records") or []
    captures = bundle.get("capture_audits") or []

    # 1. Cart Merkle root + Buyer AuthCommit verification (P1)
    if not cart_items or not auth_commit or not auth_commit_sig:
        return _fail("MISSING_AUTH_COMMIT", "Missing initial cart manifest or Buyer AuthCommit signature")
    try:
        tree = build_cart_merkle_tree(cart_items)
    except (KeyError, ValueError, TypeError) as exc:
        return _fail("INVALID_CART_LEAF", f"Invalid checkout cart leaf specification: {exc}")

    if auth_commit.get("h_cart") != tree.root_hex:
        return _fail("CART_MERKLE_MISMATCH", "Cart Merkle root does not match initial line items")
    if auth_commit.get("pk_b") != pk_buyer_hex or auth_commit.get("pk_m") != pk_merchant_hex:
        return _fail("AUTH_COMMIT_KEY_MISMATCH", "AuthCommit keys do not match arbitrator public keys")
    if not verify_auth_commit(auth_commit, auth_commit_sig):
        return _fail("INVALID_AUTH_COMMIT_SIG", "Buyer Ed25519 AuthCommit signature invalid")

    # 2. Integer minor-unit monetary conservation check (P5)
    try:
        total_cents = int(order["total_cents"])
        captured_cents = int(order["captured_cents"])
        held_cents = int(order["held_cents"])
        voided_cents = int(order["voided_cents"])
        assert_monetary_conservation(total_cents, captured_cents, held_cents, voided_cents)
    except (KeyError, TypeError, ValueError) as exc:
        return _fail("CONSERVATION_VIOLATION", str(exc))

    cart_sum_cents = sum(leaf.line_cents for leaf in tree.leaves)
    if cart_sum_cents != total_cents or int(auth_commit.get("total_cents", -1)) != total_cents:
        return _fail("CART_TOTAL_MISMATCH", "Order total_cents diverges from checkout cart Merkle sum")

    settled_cap_sum = sum(int(cap.get("amount_cents", -1)) for cap in captures)
    if settled_cap_sum != captured_cents:
        return _fail(
            "CAPTURE_LEDGER_SKEW",
            f"Sum of capture audits ({settled_cap_sum}c) != order captured_cents ({captured_cents}c)",
        )

    # 3. Reauthorization lineage hash chain verification (P2)
    valid_reauth_hashes: Dict[str, str] = {}
    auth_0 = str(auth_commit.get("auth_0", ""))
    try:
        expected_h0 = compute_reauth_genesis(auth_0, total_cents)
    except ValueError as exc:
        return _fail("INVALID_REAUTH_GENESIS", str(exc))
    valid_reauth_hashes[auth_0] = expected_h0

    prev_hash = expected_h0
    prev_auth = auth_0
    for epoch_idx, ep in enumerate(reauth_epochs):
        cur_auth = str(ep.get("auth_id", ""))
        ep_hash = str(ep.get("reauth_chain_hash", ""))
        rem_cents = int(ep.get("uncaptured_cents", -1))
        if int(ep.get("epoch", -1)) == 0:
            if cur_auth != auth_0 or ep_hash != expected_h0:
                return _fail("REAUTH_GENESIS_MISMATCH", f"Epoch 0 mismatch at index {epoch_idx}")
            continue
        try:
            computed_next = compute_reauth_next(prev_hash, prev_auth, cur_auth, rem_cents)
        except ValueError as exc:
            return _fail("REAUTH_LINEAGE_BROKEN", str(exc))
        if computed_next != ep_hash:
            return _fail("REAUTH_LINEAGE_BROKEN", f"Broken /reauthorize chain link at epoch {ep.get('epoch')}")
        valid_reauth_hashes[cur_auth] = ep_hash
        prev_hash = ep_hash
        prev_auth = cur_auth

    for cap in captures:
        c_auth = str(cap.get("auth_id", ""))
        c_rhash = str(cap.get("reauth_chain_hash", ""))
        if c_auth not in valid_reauth_hashes or valid_reauth_hashes[c_auth] != c_rhash:
            return _fail(
                "CAPTURE_UNLINKED_AUTH",
                f"Capture {cap.get('paypal_capture_id')} uses unlinked auth_id/reauth_hash",
            )

    # 4. Signed Delay Notice verification (P3)
    notice_hashes: Dict[str, Dict[str, Any]] = {}
    for n in notices:
        payload_n = n.get("notice_payload") or {}
        sig_m = str(n.get("merchant_sig", ""))
        if not verify_delay_notice(pk_merchant_hex, payload_n, sig_m):
            return _fail("INVALID_NOTICE_SIG", f"Invalid merchant signature on notice {n.get('id')}")
        nh = hash_delay_notice(payload_n)
        if n.get("notice_hash") != nh:
            return _fail("NOTICE_HASH_MISMATCH", f"Stored notice_hash diverges on notice {n.get('id')}")
        notice_hashes[nh] = payload_n

    # 5. Reconstruct & verify dual-signed consent hash chain + STH_k checkpoints (P4)
    expected_prev = GENESIS_HASH
    seq_to_chain: Dict[int, str] = {}
    seq_to_sth: Dict[int, Dict[str, Any]] = {}

    for idx, rec in enumerate(consents, start=1):
        seq = rec.get("seq")
        if seq != idx:
            return _fail("SEQUENCE_GAP", f"Expected consent seq={idx}, got seq={seq}", checked_consents=idx - 1)
        if rec.get("prev_hash") != expected_prev:
            return _fail(
                "CHAIN_LINK_BROKEN",
                f"Broken prev_hash at seq={seq}",
                checked_consents=idx - 1,
            )

        nh = str(rec.get("notice_hash", ""))
        if nh not in notice_hashes:
            return _fail("UNKNOWN_NOTICE_REF", f"Consent seq={seq} references unverified notice", checked_consents=idx - 1)
        notice_obj = notice_hashes[nh]
        if int(rec.get("item_idx", -1)) != int(notice_obj["item_idx"]) or int(rec.get("delay_round", -1)) != int(notice_obj["delay_round"]):
            return _fail(
                "CONSENT_NOTICE_MISMATCH",
                f"Consent seq={seq} item_idx/delay_round does not match referenced notice {nh[:12]}",
                checked_consents=idx - 1,
            )

        c_auth = str(rec.get("auth_id", ""))
        c_rhash = str(rec.get("reauth_hash", ""))
        if valid_reauth_hashes.get(c_auth) != c_rhash:
            return _fail("CONSENT_REAUTH_MISMATCH", f"Consent seq={seq} reauth link invalid", checked_consents=idx - 1)

        try:
            rebuilt = build_consent_payload(
                seq=seq,
                prev_hash=expected_prev,
                order_ref=str(rec["order_ref"]),
                item_idx=int(rec["item_idx"]),
                delay_round=int(rec["delay_round"]),
                auth_id=c_auth,
                reauth_hash=c_rhash,
                notice_hash=nh,
                choice=str(rec["choice"]),
                swapped_sku=rec.get("swapped_sku"),
                swapped_cents=rec.get("swapped_cents"),
                displayed_text=str(rec["displayed_text"]),
                locale=str(rec.get("locale", "en")),
                ts_utc=str(rec["ts_utc"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            return _fail("INVALID_CONSENT_ROW", f"Malformed consent seq={seq}: {exc}", checked_consents=idx - 1)

        stored_payload_str = rec.get("canonical_payload")
        if stored_payload_str is not None and stored_payload_str != "" and stored_payload_str != _canonical(rebuilt):
            return _fail(
                "COLUMN_PAYLOAD_SKEW",
                f"Materialized columns diverge from canonical_payload at seq={seq}",
                checked_consents=idx - 1,
            )

        sig_b = str(rec.get("buyer_sig", ""))
        if not verify_consent(pk_buyer_hex, rebuilt, sig_b):
            return _fail(
                "INVALID_BUYER_SIG",
                f"Invalid buyer Ed25519 signature at consent seq={seq}",
                checked_consents=idx - 1,
            )

        computed_head = compute_chain_digest(expected_prev, rebuilt, sig_b)
        if rec.get("chain_digest") != computed_head:
            return _fail(
                "CHAIN_DIGEST_MISMATCH",
                f"Consent chain digest mismatch at seq={seq}",
                checked_consents=idx - 1,
            )

        sth_payload = rec.get("sth") or {}
        sth_sig = str(rec.get("sth_sig_m", ""))
        if sth_payload.get("seq") != seq or sth_payload.get("chain_head") != computed_head:
            return _fail("STH_HEAD_MISMATCH", f"Merchant STH checkpoint mismatch at seq={seq}", checked_consents=idx - 1)
        if not verify_sth(pk_merchant_hex, sth_payload, sth_sig):
            return _fail("INVALID_STH_SIG", f"Invalid merchant STH signature at seq={seq}", checked_consents=idx - 1)

        expected_prev = computed_head
        seq_to_chain[seq] = computed_head
        seq_to_sth[seq] = sth_payload

    # 6. Bilateral Witness Checkpoints against tail truncation & equivocation (P4)
    verified_cp = 0
    for cp in buyer_checkpoints or ():
        sth = cp.get("sth") or {}
        sig_m = str(cp.get("sig_m", ""))
        if not verify_sth(pk_merchant_hex, sth, sig_m):
            return _fail(
                "INVALID_CHECKPOINT_SIG",
                "Buyer-presented witness checkpoint STH failed merchant Ed25519 verification",
                checked_consents=len(consents),
                verified_checkpoints=verified_cp,
            )
        cp_seq = int(sth.get("seq", -1))
        if cp_seq > len(consents):
            return _fail(
                "TAIL_TRUNCATION_PROVEN",
                f"Merchant log contains {len(consents)} entries but signed buyer witness STH_{cp_seq}",
                checked_consents=len(consents),
                verified_checkpoints=verified_cp,
                details={"merchant_len": len(consents), "buyer_witness_seq": cp_seq},
            )
        if seq_to_chain.get(cp_seq) != sth.get("chain_head") or seq_to_sth.get(cp_seq) != sth:
            return _fail(
                "MERCHANT_EQUIVOCATION_PROVEN",
                f"History equivocation at seq={cp_seq}: signed buyer STH conflicts with merchant bundle",
                checked_consents=len(consents),
                verified_checkpoints=verified_cp,
                details={"seq": cp_seq, "expected_head": sth.get("chain_head"), "bundle_head": seq_to_chain.get(cp_seq)},
            )
        verified_cp += 1

    # 7. P1 SWAP & P3 FTC Tier-2 explicit opt-in verification across captures (P1, P3)
    for cap in captures:
        ctype = cap.get("capture_type")
        cap_amt = int(cap.get("amount_cents", -1))
        cap_auth = str(cap.get("auth_id", ""))
        cap_rhash = str(cap.get("reauth_chain_hash", ""))
        cap_item_idx = cap.get("item_idx")

        if ctype == "SWAP":
            cap_sku = cap.get("settled_sku")
            matching_swap = [
                rec
                for rec in consents
                if rec.get("choice") == "SWAP"
                and str(rec.get("auth_id", "")) == cap_auth
                and str(rec.get("reauth_hash", "")) == cap_rhash
                and int(rec.get("swapped_cents") or -1) == cap_amt
                and (cap_item_idx is None or int(rec.get("item_idx", -1)) == int(cap_item_idx))
                and (cap_sku is None or rec.get("swapped_sku") == cap_sku)
            ]
            if not matching_swap:
                return _fail(
                    "UNCONSENTED_OR_SKEWED_SWAP",
                    f"SWAP capture {cap.get('paypal_capture_id')} lacks matching buyer Ed25519 SWAP consent for SKU/amount/auth",
                    checked_consents=len(consents),
                )

        if ctype in ("DELAYED_RESOLUTION", "SWAP"):
            matching_notices = [
                (nh, np)
                for nh, np in notice_hashes.items()
                if cap_item_idx is None or np.get("item_idx") == cap_item_idx
            ]
            # Evaluate the latest notice per item_idx (higher delay_round supersedes prior notices)
            latest_by_item: Dict[int, tuple[str, Dict[str, Any]]] = {}
            for nh, np in matching_notices:
                idx_key = int(np["item_idx"])
                cur = latest_by_item.get(idx_key)
                if cur is None or int(np["delay_round"]) >= int(cur[1]["delay_round"]):
                    latest_by_item[idx_key] = (nh, np)

            for nh, np in latest_by_item.values():
                tier = classify_ftc_tier(
                    int(np["delay_round"]),
                    int(np["delay_days"]),
                    bool(np["is_definite"]),
                )
                if tier == FTC_TIER_2_OPT_IN:
                    has_optin = any(
                        rec.get("notice_hash") == nh and rec.get("choice") in ("WAIT", "SWAP")
                        for rec in consents
                    )
                    if not has_optin:
                        return _fail(
                            "FTC_TIER2_MISSING_OPT_IN",
                            f"Tier-2 delay capture missing explicit WAIT/SWAP buyer signature for active notice {nh[:12]}",
                            checked_consents=len(consents),
                        )

    return DisputeVerdict(
        valid=True,
        code="VALID_DISPUTE_BUNDLE",
        reason="Cart Merkle commitment, conservation, reauth chain, FTC rules, and bilateral witness checkpoints verified",
        checked_consents=len(consents),
        verified_checkpoints=verified_cp,
    )


def _canonical(payload: Dict[str, Any]) -> str:
    from backend.protocol.merkle import canonical_json

    return canonical_json(payload)
