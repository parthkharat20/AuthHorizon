"""Ed25519 signatures, reauthorization lineage hashes, and bilateral STH_k checkpoints."""

import hashlib
from typing import Any, Dict, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from backend.protocol.merkle import canonical_json

GENESIS_HASH = "0" * 64

INIT_DOMAIN = b"SPLITLINK_INIT_V1"
REAUTH_DOMAIN = b"SPLITLINK_REAUTH_V1"
NOTICE_DOMAIN = b"SPLITLINK_NOTICE_V1"
CONSENT_DOMAIN = b"SPLITLINK_CONSENT_V1"
CHAIN_DOMAIN = b"SPLITLINK_CHAIN_V1"
STH_DOMAIN = b"SPLITLINK_STH_V1"


def generate_keypair() -> Tuple[str, str]:
    """Generate a fresh Ed25519 keypair as (private_hex, public_hex)."""
    sk = Ed25519PrivateKey.generate()
    return _serialize_keypair(sk)


def keypair_from_seed(seed_label: str) -> Tuple[str, str]:
    """Deterministically derive an Ed25519 keypair from an arbitrary string seed label."""
    seed_bytes = hashlib.sha256(seed_label.encode("utf-8")).digest()
    sk = Ed25519PrivateKey.from_private_bytes(seed_bytes)
    return _serialize_keypair(sk)


def _serialize_keypair(sk: Ed25519PrivateKey) -> Tuple[str, str]:
    sk_raw = sk.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pk_raw = sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return sk_raw.hex(), pk_raw.hex()


def _domain_digest(domain_tag: bytes, payload: Dict[str, Any]) -> bytes:
    msg = canonical_json(payload).encode("utf-8")
    return hashlib.sha256(domain_tag + msg).digest()


def sign_domain_payload(sk_hex: str, domain_tag: bytes, payload: Dict[str, Any]) -> str:
    """Compute Ed25519 signature over SHA-256(domain_tag || canonical_json(payload))."""
    sk = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(sk_hex))
    return sk.sign(_domain_digest(domain_tag, payload)).hex()


def verify_domain_payload(
    pk_hex: str,
    domain_tag: bytes,
    payload: Dict[str, Any],
    sig_hex: str,
) -> bool:
    """Verify Ed25519 signature against domain-separated canonical JSON payload digest."""
    if not pk_hex or not sig_hex:
        return False
    try:
        pk = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pk_hex))
        sig = bytes.fromhex(sig_hex)
        pk.verify(sig, _domain_digest(domain_tag, payload))
        return True
    except (ValueError, InvalidSignature):
        return False


def _enforce_disjoint_keys(pk_buyer: str, pk_merchant: str) -> None:
    if not pk_buyer or not pk_merchant:
        raise ValueError("Both buyer and merchant public keys are required")
    if pk_buyer.lower() == pk_merchant.lower():
        raise ValueError(
            "PKI role-domain violation: buyer public key and merchant public key must differ"
        )


def build_auth_commit_payload(
    *,
    order_ref: str,
    auth_0: str,
    h_cart: str,
    total_cents: int,
    promised_ship_ts: str,
    pk_b: str,
    pk_m: str,
) -> Dict[str, Any]:
    """Build canonical AuthCommit structure binding cart root and role-disjoint PKI keys."""
    _enforce_disjoint_keys(pk_b, pk_m)
    if total_cents <= 0:
        raise ValueError("AuthCommit total_cents must be positive")
    return {
        "auth_0": auth_0,
        "h_cart": h_cart,
        "order_ref": order_ref,
        "pk_b": pk_b,
        "pk_m": pk_m,
        "promised_ship_ts": promised_ship_ts,
        "total_cents": int(total_cents),
    }


def sign_auth_commit(sk_buyer_hex: str, payload: Dict[str, Any]) -> str:
    """Sign checkout AuthCommit with Buyer Ed25519 private key."""
    _enforce_disjoint_keys(payload["pk_b"], payload["pk_m"])
    return sign_domain_payload(sk_buyer_hex, INIT_DOMAIN, payload)


def verify_auth_commit(payload: Dict[str, Any], sig_b_hex: str) -> bool:
    """Verify checkout AuthCommit signature and enforce PKI role separation (pk_b != pk_m)."""
    try:
        _enforce_disjoint_keys(str(payload.get("pk_b", "")), str(payload.get("pk_m", "")))
    except ValueError:
        return False
    return verify_domain_payload(str(payload["pk_b"]), INIT_DOMAIN, payload, sig_b_hex)


def compute_reauth_genesis(auth_0: str, total_cents: int) -> str:
    """Compute epoch-0 reauthorization lineage hash h_0."""
    if not auth_0 or total_cents <= 0:
        raise ValueError("Invalid genesis reauthorization inputs")
    data = f"GENESIS|{auth_0}|{int(total_cents)}".encode("utf-8")
    return hashlib.sha256(REAUTH_DOMAIN + data).hexdigest()


def compute_reauth_next(
    prev_hash: str,
    prev_auth_id: str,
    next_auth_id: str,
    remaining_cents: int,
) -> str:
    """Compute monotonic chained lineage hash h_r linking auth_{r-1} -> auth_r."""
    if not prev_hash or not prev_auth_id or not next_auth_id or prev_auth_id == next_auth_id:
        raise ValueError("Invalid reauthorization handle rotation parameters")
    if remaining_cents < 0:
        raise ValueError("remaining_cents cannot be negative")
    data = f"{prev_hash}|{prev_auth_id}|{next_auth_id}|{int(remaining_cents)}".encode("utf-8")
    return hashlib.sha256(REAUTH_DOMAIN + data).hexdigest()


def build_delay_notice_payload(
    *,
    order_ref: str,
    item_idx: int,
    delay_round: int,
    promised_ts: str,
    noticed_ts: str,
    delay_days: int,
    is_definite: bool,
    deadline_ts: str,
    auth_id: str,
    reauth_hash: str,
) -> Dict[str, Any]:
    """Build canonical Merchant Delay Notice commitment N_{i,r}."""
    return {
        "auth_id": auth_id,
        "deadline_ts": deadline_ts,
        "delay_days": int(delay_days),
        "delay_round": int(delay_round),
        "is_definite": bool(is_definite),
        "item_idx": int(item_idx),
        "noticed_ts": noticed_ts,
        "order_ref": order_ref,
        "promised_ts": promised_ts,
        "reauth_hash": reauth_hash,
    }


def hash_delay_notice(notice_payload: Dict[str, Any]) -> str:
    """Compute domain-separated digest H(SPLITLINK_NOTICE_V1 || Canonical(N_{i,r}))."""
    return _domain_digest(NOTICE_DOMAIN, notice_payload).hex()


def sign_delay_notice(sk_merchant_hex: str, notice_payload: Dict[str, Any]) -> str:
    """Sign Delay Notice commitment N_{i,r} with Merchant Ed25519 private key."""
    return sign_domain_payload(sk_merchant_hex, NOTICE_DOMAIN, notice_payload)


def verify_delay_notice(
    pk_merchant_hex: str,
    notice_payload: Dict[str, Any],
    sig_m_hex: str,
) -> bool:
    """Verify Merchant signature over Delay Notice commitment N_{i,r}."""
    return verify_domain_payload(pk_merchant_hex, NOTICE_DOMAIN, notice_payload, sig_m_hex)


def build_consent_payload(
    *,
    seq: int,
    prev_hash: str,
    order_ref: str,
    item_idx: int,
    delay_round: int,
    auth_id: str,
    reauth_hash: str,
    notice_hash: str,
    choice: str,
    swapped_sku: Optional[str],
    swapped_cents: Optional[int],
    displayed_text: str,
    locale: str,
    ts_utc: str,
) -> Dict[str, Any]:
    """Construct complete canonical ConsentPayload_k committing every materialized ledger column."""
    if seq < 1:
        raise ValueError("Consent sequence number must start at 1")
    return {
        "auth_id": auth_id,
        "choice": choice,
        "delay_round": int(delay_round),
        "displayed_text": displayed_text,
        "item_idx": int(item_idx),
        "locale": locale or "en",
        "notice_hash": notice_hash,
        "order_ref": order_ref,
        "prev_hash": prev_hash,
        "reauth_hash": reauth_hash,
        "seq": int(seq),
        "swapped_cents": int(swapped_cents) if swapped_cents is not None else None,
        "swapped_sku": swapped_sku,
        "ts_utc": ts_utc,
    }


def sign_consent(sk_buyer_hex: str, consent_payload: Dict[str, Any]) -> str:
    """Sign ConsentPayload_k using Buyer Ed25519 private key."""
    return sign_domain_payload(sk_buyer_hex, CONSENT_DOMAIN, consent_payload)


def verify_consent(
    pk_buyer_hex: str,
    consent_payload: Dict[str, Any],
    sig_b_hex: str,
) -> bool:
    """Verify Buyer Ed25519 signature over ConsentPayload_k."""
    return verify_domain_payload(pk_buyer_hex, CONSENT_DOMAIN, consent_payload, sig_b_hex)


def compute_chain_digest(
    prev_hash: str,
    consent_payload: Dict[str, Any],
    sig_b_hex: str,
) -> str:
    """Compute immutable SHA-256 chain link binding prev_hash, ConsentPayload_k, and sig_B."""
    if not prev_hash or not sig_b_hex:
        raise ValueError("prev_hash and buyer signature are required for chain linking")
    blob = (
        CHAIN_DOMAIN
        + prev_hash.encode("utf-8")
        + b"|"
        + canonical_json(consent_payload).encode("utf-8")
        + b"|"
        + sig_b_hex.encode("utf-8")
    )
    return hashlib.sha256(blob).hexdigest()


def build_sth_payload(
    *,
    order_ref: str,
    seq: int,
    chain_head: str,
    captured_cents: int,
    held_cents: int,
    voided_cents: int,
    reauth_hash: str,
    ts_utc: str,
) -> Dict[str, Any]:
    """Build Signed Tree/Chain Head checkpoint receipt STH_k issued to Buyer witness store."""
    return {
        "captured_cents": int(captured_cents),
        "chain_head": chain_head,
        "held_cents": int(held_cents),
        "order_ref": order_ref,
        "reauth_hash": reauth_hash,
        "seq": int(seq),
        "ts_utc": ts_utc,
        "voided_cents": int(voided_cents),
    }


def sign_sth(sk_merchant_hex: str, sth_payload: Dict[str, Any]) -> str:
    """Counter-sign STH_k witness checkpoint with Merchant Ed25519 private key."""
    return sign_domain_payload(sk_merchant_hex, STH_DOMAIN, sth_payload)


def verify_sth(
    pk_merchant_hex: str,
    sth_payload: Dict[str, Any],
    sig_m_hex: str,
) -> bool:
    """Verify Merchant Ed25519 signature over buyer-held STH_k witness checkpoint."""
    return verify_domain_payload(pk_merchant_hex, STH_DOMAIN, sth_payload, sig_m_hex)
