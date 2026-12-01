"""Domain-separated SHA-256 Cart Merkle Tree commitments for Split-Link P1."""

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Dict, List, Sequence

LEAF_DOMAIN = b"SPLITLINK_LEAF_V1"
NODE_DOMAIN = b"SPLITLINK_NODE_V1"


def canonical_json(obj: Any) -> str:
    """Serialize data deterministically across encoders (UTF-8, sorted keys, no spaces)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True)
class CartLeaf:
    """Canonical representation of one checkout cart line item in minor units."""

    idx: int
    sku: str
    unit_cents: int
    qty: int
    line_cents: int

    def __post_init__(self) -> None:
        if self.idx < 0:
            raise ValueError("CartLeaf idx must be non-negative")
        if not self.sku:
            raise ValueError("CartLeaf sku cannot be empty")
        if self.unit_cents <= 0 or self.qty < 1:
            raise ValueError("CartLeaf unit_cents and qty must be positive")
        if self.line_cents != self.unit_cents * self.qty:
            raise ValueError(
                f"CartLeaf line_cents mismatch: {self.line_cents} != {self.unit_cents} * {self.qty}"
            )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "idx": self.idx,
            "line_cents": self.line_cents,
            "qty": self.qty,
            "sku": self.sku,
            "unit_cents": self.unit_cents,
        }


def hash_cart_leaf(leaf: CartLeaf) -> bytes:
    """Compute SPLITLINK_LEAF_V1 domain-separated SHA-256 digest of a cart item leaf."""
    return hashlib.sha256(LEAF_DOMAIN + canonical_json(leaf.to_dict()).encode("utf-8")).digest()


def _hash_merkle_node(left: bytes, right: bytes) -> bytes:
    """Compute SPLITLINK_NODE_V1 domain-separated internal node hash."""
    return hashlib.sha256(NODE_DOMAIN + left + right).digest()


@dataclass(frozen=True)
class CartMerkleTree:
    """Balanced binary SHA-256 Merkle tree committing exact checkout items and minor units."""

    root_hex: str
    leaves: tuple[CartLeaf, ...]
    levels: tuple[tuple[bytes, ...], ...]

    def get_proof(self, item_idx: int) -> List[Dict[str, str]]:
        """Build an inclusion proof of sibling hashes from leaf `item_idx` up to root."""
        if item_idx < 0 or item_idx >= len(self.leaves):
            raise IndexError(f"item_idx {item_idx} out of bounds for {len(self.leaves)} leaves")
        proof: List[Dict[str, str]] = []
        idx = item_idx
        for level in self.levels[:-1]:
            if idx % 2 == 0:
                sib_idx = idx + 1 if (idx + 1) < len(level) else idx
                proof.append({"position": "right", "hash": level[sib_idx].hex()})
            else:
                sib_idx = idx - 1
                proof.append({"position": "left", "hash": level[sib_idx].hex()})
            idx //= 2
        return proof


def build_cart_merkle_tree(items: Sequence[Dict[str, Any]]) -> CartMerkleTree:
    """Construct a CartMerkleTree from ordered line-item dicts (`sku`, `unit_cents`, `qty`)."""
    if not items:
        raise ValueError("Cannot build CartMerkleTree for an empty cart")

    leaves: List[CartLeaf] = []
    for idx, item in enumerate(items):
        unit_cents = int(item["unit_cents"])
        qty = int(item.get("qty", item.get("quantity", 1)))
        line_cents = int(item.get("line_cents", unit_cents * qty))
        leaves.append(
            CartLeaf(
                idx=idx,
                sku=str(item["sku"]),
                unit_cents=unit_cents,
                qty=qty,
                line_cents=line_cents,
            )
        )

    current_level = tuple(hash_cart_leaf(leaf) for leaf in leaves)
    levels: List[tuple[bytes, ...]] = [current_level]
    while len(current_level) > 1:
        next_level: List[bytes] = []
        for i in range(0, len(current_level), 2):
            left = current_level[i]
            right = current_level[i + 1] if (i + 1) < len(current_level) else left
            next_level.append(_hash_merkle_node(left, right))
        current_level = tuple(next_level)
        levels.append(current_level)

    return CartMerkleTree(
        root_hex=current_level[0].hex(),
        leaves=tuple(leaves),
        levels=tuple(levels),
    )


def verify_cart_inclusion(
    root_hex: str,
    leaf: CartLeaf,
    proof: Sequence[Dict[str, str]],
) -> bool:
    """Verify a leaf's inclusion proof against an expected CartMerkleTree root digest."""
    try:
        current = hash_cart_leaf(leaf)
        for step in proof:
            sib = bytes.fromhex(step["hash"])
            pos = step["position"]
            if pos == "right":
                current = _hash_merkle_node(current, sib)
            elif pos == "left":
                current = _hash_merkle_node(sib, current)
            else:
                return False
        return current.hex() == root_hex
    except (KeyError, ValueError, TypeError):
        return False
