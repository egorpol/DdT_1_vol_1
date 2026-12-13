# Validation & AI Editorial Gate Guide

Validation combines:

1. **Shared MEI 5.1 CMN conformance (CAMAT `0.2.12`)**: XML references, pinned RELAX NG (`schemas/mei-CMN-5.1.rng`), official MEI Schematron (`saxonche`), local resource checks, optional Verovio `6.4.1` rendering and CAMAT consumer parsing.
2. **Edition policy (`validation/profile.json`, `validation/rules.py`)**: DdT 1 vol. 1 header metadata (`src.ddt1892`, `urn:nbn:de:bvb:12-bsb00023110-0`), persistent event IDs, facsimile surface/zone topology, editorial annotations, and release sign-off checks.
3. **Musical & accidental lint (`scripts/musical_lint.py`, `scripts/regenerate_accid_ges.py`)**: Keyboard/organ ranges (`organ_upper`, `organ_lower`), accidental clashes, tie pitch checks, octave displacements, barline checks, and deterministic `@accid.ges` regeneration.
4. **Closed-loop page/system gate (`scripts/gate_check.py`)**: Wraps RELAX NG, Schematron (with immediate `LC_NUMERIC=C` reset), CAMAT consistency, `@accid.ges`, `musical_lint`, and Verovio `6.4.1` rendering for per-page / per-system AI editing iterations.

## Critical Notices

- **Locale safety:** On systems where `LC_NUMERIC` is a comma-decimal locale (such as `de_DE.UTF-8`), initializing `saxonche.PySaxonProcessor()` mutates process-global C `LC_NUMERIC`, breaking subsequent Verovio SVG coordinates. All validators and renderers in this repository enforce `LC_NUMERIC=C`.
- **Kritische Bemerkungen:** All 46 critical remarks from Max Seiffert's 1892 edition (`bsb00023110_00016`–`00017`) live in `validation/kritische_bemerkungen.json` (`23 + 10 + 13 = 46`).
