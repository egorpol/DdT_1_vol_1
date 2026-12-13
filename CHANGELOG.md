# Changelog

All notable changes to this edition are recorded here.

## [Unreleased]

### Added

- Initial repository scaffold for Samuel Scheidt, *Tabulatura Nova* (DdT 1, vol. 1, ed. Max Seiffert, 1892; BSB `bsb00023110`), ported from `DdT_1_vol_29_30` with `camat==0.2.12` and `verovio==6.4.1`, plus keyboard/organ MIDI playback ported from `DdT_1_vol_11`.
- Full transcription of Max Seiffert's 46 *Kritische Bemerkungen* (`00016`–`00017`, `23 + 10 + 13 = 46`) in `validation/kritische_bemerkungen.json`.
- Stage 0 deterministic pre-pass (`scripts/stage0_prepass.py`): strips raw OMR `<sb>` / mid-page `<pb>`, reconstructs exact system layout from `*_measure_annotations.xml` y-bands (filtering spurious header boxes such as `00071` zone 1), normalizes Staff 2 layers `5–8 → 1–4`, applies cut-time `4/2 sym="cut"` / common-time `4/4 sym="common"` meter rules, and generates BSB facsimile + `LC_NUMERIC=C`-guarded Verovio crops.
- Closed-loop AI editorial engine (`scripts/ai_editorial_loop/`): typed JSON patch applier (`scripts/apply_system_edits.py`), compact per-voice notation DSL parser/MEI 5.1 compiler, deterministic multi-stage gate (`scripts/gate_check.py`: XML/whitespace, RELAX NG, `saxonche` Schematron with `LC_NUMERIC=C` reset, CAMAT consistency, `@accid.ges`, Scheidt `musical_lint`, Verovio render verification), per-system context bundle builder, and interactive 3-pane HTML review generator (`scripts/render_3pane_review.py`).
