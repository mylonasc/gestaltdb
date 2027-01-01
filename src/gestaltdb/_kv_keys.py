"""Shared key-encoding and snapshot-identity helpers for KV store backends."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Iterable

_TYPED_ADJ_SEP = b"\x1f"
MAX_PORTABLE_INDEX_KEY_BYTES = 511


@dataclass(frozen=True)
class ReadSnapshotIdentity:
    """Backend identity for one pinned mutable-state read horizon."""

    backend: str
    kind: str
    sequence: int | None
    verifiable: bool


def _checked_index_key(key: bytes) -> bytes:
    if len(key) > MAX_PORTABLE_INDEX_KEY_BYTES:
        raise ValueError(
            f"encoded index key exceeds the portable {MAX_PORTABLE_INDEX_KEY_BYTES}-byte limit"
        )
    return key


def _to_bytes(value: object) -> bytes:
    """Normalize an index component to bytes.

    Args:
        value: Bytes or string-like value.

    Returns:
        Bytes suitable for key encoding.

    Examples:
        >>> _to_bytes("Drug")
        b'Drug'
    """
    if isinstance(value, bytes):
        return value
    return str(value).encode("utf-8")


def _index_part(value: object) -> bytes:
    """Encode one index key component safely.

    Args:
        value: Raw component value.

    Returns:
        URL-safe base64 bytes without padding.

    Examples:
        >>> _index_part("Drug")
        b'RHJ1Zw'
    """
    return base64.urlsafe_b64encode(_to_bytes(value)).rstrip(b"=")


def _index_key(index_name: str, key_parts: Iterable[bytes], value: bytes = b"") -> bytes:
    """Build a sorted index key.

    Args:
        index_name: Logical index name.
        key_parts: Ordered prefix components.
        value: Stored entity ID or payload.

    Returns:
        Encoded key in the shared index namespace.

    Examples:
        >>> _index_key("node_label", [b"Drug"], b"drug-1").startswith(b"I")
        True
    """
    parts = [_index_part(index_name)]
    parts.extend(_index_part(part) for part in key_parts)
    parts.append(_index_part(value))
    return _checked_index_key(b"I" + _TYPED_ADJ_SEP + _TYPED_ADJ_SEP.join(parts))


def _index_prefix(index_name: str, key_parts: Iterable[bytes]) -> bytes:
    """Build the prefix used for sorted index scans.

    Args:
        index_name: Logical index name.
        key_parts: Ordered prefix components.

    Returns:
        Encoded prefix ending with the index separator.

    Examples:
        >>> _index_prefix("node_label", [b"Drug"]).startswith(b"I")
        True
    """
    parts = [_index_part(index_name)]
    parts.extend(_index_part(part) for part in key_parts)
    return _checked_index_key(
        b"I" + _TYPED_ADJ_SEP + _TYPED_ADJ_SEP.join(parts) + _TYPED_ADJ_SEP
    )


def _range_index_key(
    index_name: str, key_parts: Iterable[bytes], range_value: bytes, value: bytes = b""
) -> bytes:
    """Build a sorted range index key."""
    parts = [_index_part(index_name)]
    parts.extend(_index_part(part) for part in key_parts)
    parts.append(range_value)
    parts.append(_index_part(value))
    return _checked_index_key(b"R" + _TYPED_ADJ_SEP + _TYPED_ADJ_SEP.join(parts))


def _range_index_prefix(index_name: str, key_parts: Iterable[bytes]) -> bytes:
    """Build the prefix used for sorted range index scans."""
    parts = [_index_part(index_name)]
    parts.extend(_index_part(part) for part in key_parts)
    return _checked_index_key(
        b"R" + _TYPED_ADJ_SEP + _TYPED_ADJ_SEP.join(parts) + _TYPED_ADJ_SEP
    )


def _validate_range_scan_options(reverse: bool, limit: int | None) -> None:
    if not isinstance(reverse, bool):
        raise TypeError("reverse must be a boolean")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise ValueError("limit must be a positive integer")
