# Editorial Workflow — AI-Assisted Closed Loop

1. **Stage 0 (Deterministic pre-pass, `scripts/stage0_prepass.py`):**
   - Strips bogus raw OMR `<sb/>` and mid-page `<pb/>`.
   - Reconstructs exact printed systems from `*_measure_annotations.xml` y-bands (filtering known spurious header boxes such as `00071` zone 1).
   - Normalizes Staff 2 layers `5–8 → 1–4` and applies cut/common meter rules.
   - Renders BSB facsimile system/measure crops and `LC_NUMERIC=C`-guarded Verovio renders.
2. **Stage 1 (Context bundling, `scripts/ai_editorial_loop/context_bundle.py`):**
   - Builds per-system bundles with incoming musical state (clefs, key, meter, cross-bar ties), compact DSL + `@xml:id` digests, CAMAT/lint diagnostics, crops, and matching *Kritische Bemerkungen*.
3. **Stage 2 (Vision editing + deterministic gate loop):**
   - Vision agents inspect BSB facsimile vs Verovio render + context bundle and emit typed JSON patch ops or compact per-voice DSL replacements (`scripts/apply_system_edits.py`).
   - Every edit passes through `scripts/gate_check.py` (RELAX NG, `saxonche` Schematron + `LC_NUMERIC=C` reset, CAMAT consistency, `@accid.ges`, `musical_lint`, Verovio render).
4. **Stage 3 (Human benchmark & escalation review, `scripts/render_3pane_review.py`):**
   - Generates a 3-pane HTML benchmark review (`Facsimile | Raw OMR | AI-Edited MEI`) with per-bar Pass/Minor/Major grading and JSON export.
   - Page 1 (`00025`, 34 bars) is graded exhaustively before scaling to pp. 6–10 (escalated queue + 15% random sample).
