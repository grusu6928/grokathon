"""Token and ID helpers for jam multiplayer."""

from __future__ import annotations

import hashlib
import secrets
import uuid


def hash_token(raw: str) -> str:
    """Return sha256 hex digest of the raw token."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def new_token() -> str:
    """Generate a URL-safe invite token."""
    return secrets.token_urlsafe(24)


def new_id(prefix: str) -> str:
    """Generate a short prefixed id, e.g. jam_a1b2c3d4e5f6."""
    return f"{prefix}{uuid.uuid4().hex[:12]}"
