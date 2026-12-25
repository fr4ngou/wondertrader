"""Shared standard-code helpers (pure standard library, zero internal dependencies)."""
from __future__ import annotations


def strip_exright_suffix(std_code: str) -> str:
    """Strip surrounding whitespace and any trailing ``+``/``-`` adjustment suffix."""
    if not std_code:
        return ""
    return std_code.strip().rstrip("+-")


__all__ = ["strip_exright_suffix"]
