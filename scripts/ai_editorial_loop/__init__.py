"""Closed-loop AI editorial infrastructure for DdT 1, Vol. 1 (Scheidt, Tabulatura Nova)."""
from __future__ import annotations

from .locale_guard import c_locale_guard, ensure_c_locale, svg_has_locale_corruption

__all__ = [
    "c_locale_guard",
    "ensure_c_locale",
    "svg_has_locale_corruption",
]
