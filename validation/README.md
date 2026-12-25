# Validation & AI Editorial Gate Guide

Validation combines:

1. **Shared MEI 5.1 CMN conformance (CAMAT `0.2.12`)**: XML references, pinned RELAX NG (`schemas/mei-CMN-5.1.rng`), official MEI Schematron (`saxonche`), local resource checks, optional Verovio `6.4.1` rendering and CAMAT consumer parsing.
2. **Edition policy (`validation/profile.json`, `validation/rules.py`)**: DdT 1 vol. 1 header metadata (`src.ddt1892`, `urn:nbn:de:bvb:12-bsb00023110-0`), persistent event IDs, facsimile surface/zone topology, editorial annotations, and release sign-off checks.
3. **Musical & accidental lint (`scripts/musical_lint.py`, `scripts/regenerate_accid_ges.py`)**: Keyboard/organ ranges (`organ_upper`, `organ_lower`), accidental clashes, tie pitch checks, octave displacements, barline checks, and deterministic `@accid.ges` regeneration.
4. **Closed-loop page/system gate (`scripts/gate_check.py`)**: Wraps RELAX NG, Schematron (with immediate `LC_NUMERIC=C` reset), CAMAT consistency, `@accid.ges`, `musical_lint`, and Verovio `6.4.1` rendering for per-page / per-system AI editing iterations.

## Publication checks

- The pinned MEI 5.1 Schematron assertion treats every `@corresp` URI as a local fragment. The edition waives that warning only for an identified `surface` whose current MEI points to one primary IIIF Canvas and has an HTTP(S) graphic. Any BSB image page in a graphic target must agree with the Canvas number. Reports retain the official findings and count waived and unwaived warnings. Unwaived warnings block release.
- CAMAT's `layer_duration_underfull` and `layer_duration_overfull` findings on ordinary measures block release. After a duration check, each `metcon="false"` measure must have a duration finding. An editorial encoding note can explain the partial bar, or the bar must have uniform layer durations and qualify as an opening anacrusis, a complementary repeat split, or a terminal repeat or final bar. The second half of an invisible-barline split must also carry `metcon="false"`. Within the same meter, the two halves must have uniform layer durations that sum to one full bar even when annotated.
- Each manifest's `file` selects the current MEI. Review accepts `<key>_corr.mei` and `<key>.mei`. For a tagged release, promote `<key>_corr.mei` to `<key>.mei` and update `pubStmt/identifier[@type="URI"]` and `versioned-URI` to reflect the release path and tag. Refresh hash-bound review attestations against the exact renamed release bytes before release validation.

## Critical Notices

- **Locale safety:** On systems where `LC_NUMERIC` is a comma-decimal locale (such as `de_DE.UTF-8`), initializing `saxonche.PySaxonProcessor()` mutates process-global C `LC_NUMERIC`, breaking subsequent Verovio SVG coordinates. All validators and renderers in this repository enforce `LC_NUMERIC=C`.
- **Kritische Bemerkungen:** All 46 critical remarks from Max Seiffert's 1892 edition (`bsb00023110_00016`–`00017`) live in `validation/kritische_bemerkungen.json` (`23 + 10 + 13 = 46`).

### Stage receipts and editorial provenance

Stage receipts commit the raw hashes of their payloads. Stage 2 resumes only from a completed, verified receipt by default. Record Stage 3 edits with `scripts/apply_system_edits.py --ledger … --work-key … --unit-id … --author …`. Publication checks the Stage 2 receipts and replays page-scoped ledger entries before assembly. Pass `--expected-ledger-head` to pin the ledger to a known head. Rest polishing runs on temporary page copies, so the recorded Stage 3 inputs remain reusable.

The tracked `validation/provenance/` index and per-work files record Band 1's available evidence and its legacy gaps. `scripts/export_provenance.py --verify-replay` reads local runs and checks the available Stage 3 history. `scripts/export_provenance.py --verify-offline` checks the tracked index, work records, and available tracked-file hashes. Run artifacts are marked `local_only`.
