"""Locale guards preventing saxonche's LC_NUMERIC mutation from corrupting Verovio SVGs.

On hosts with comma-decimal locales (such as LC_NUMERIC=de_DE.UTF-8), initializing
saxonche.PySaxonProcessor() mutates C-level LC_NUMERIC from "C" to the environment
locale, causing Verovio's SVG serializer to emit decimal commas (e.g.
``scale(0,72, 0,72)``) and collapse SMuFL glyphs to (0, 0).
"""
from __future__ import annotations

import contextlib
import locale
import os
import re
from typing import Iterator

# Matches decimal commas inside SVG transforms/attributes emitted under comma locales:
# e.g. scale(0,72, 0,72), stroke-width="0,5", opacity="0,85"
# Intentionally does NOT match valid integer pairs like scale(1,-1) or translate(100, 200).
_LOCALE_CORRUPTION_PATTERNS = (
    re.compile(r"scale\(\s*-?\d+,\d+\s*,\s*-?\d+,\d+\s*\)"),
    re.compile(r'stroke-width="\d+,\d+"'),
    re.compile(r'opacity="\d+,\d+"'),
    re.compile(r'font-size="\d+,\d+'),
)


def ensure_c_locale() -> str:
    """Force LC_NUMERIC=C in both process environment and C runtime locale.

    POSIX ``LC_ALL`` overrides ``LC_NUMERIC``, so any non-C/POSIX ``LC_ALL``
    must be cleared (preserving it into ``LANG`` if unset) before setting
    ``LC_NUMERIC=C``; otherwise ``saxonche.PySaxonProcessor()`` still switches
    C-level numeric formatting to comma decimals.
    """
    lc_all = os.environ.get("LC_ALL")
    if lc_all and lc_all not in ("C", "POSIX"):
        os.environ.setdefault("LANG", lc_all)
        os.environ.pop("LC_ALL", None)
    os.environ["LC_NUMERIC"] = "C"
    try:
        return locale.setlocale(locale.LC_NUMERIC, "C")
    except locale.Error:
        return locale.setlocale(locale.LC_NUMERIC, None)


@contextlib.contextmanager
def c_locale_guard() -> Iterator[None]:
    """Ensure LC_NUMERIC=C before entering and immediately after exiting a block."""
    ensure_c_locale()
    try:
        yield
    finally:
        ensure_c_locale()


def svg_has_locale_corruption(svg_text: str) -> list[str]:
    """Return any comma-decimal SVG corruption matches (empty list means clean)."""
    hits: list[str] = []
    for pattern in _LOCALE_CORRUPTION_PATTERNS:
        for match in pattern.finditer(svg_text):
            hits.append(match.group(0))
            if len(hits) >= 10:
                return hits
    return hits
