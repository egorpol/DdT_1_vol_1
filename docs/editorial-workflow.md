# Editorial Workflow — AI-Assisted Closed Loop

1. **Stage 0 (Deterministic pre-pass, `scripts/stage0_prepass.py`):**
   - Strips bogus raw OMR `<sb/>` and mid-page `<pb/>`.
   - Reconstructs exact printed systems from `*_measure_annotations.xml` y-bands (filtering known spurious header boxes such as `00071` zone 1).
   - Aligns measure-count mismatches with the confidence-gated global DP aligner (`scripts/ai_editorial_loop/aligner.py`, inserting `<measure type="omr-placeholder">` on high-confidence `aligned_dp` pages and requiring explicit `--alignment-override` JSON on `needs_review` pages).
   - Normalizes Staff 2 layers `5–8 → 1–4`, applies cut/common meter rules (plus repeatable `--meter-override PAGE:MEASURE=COUNT/UNIT[:SYM]` where OMR misreads a meter change), and generates BSB facsimile + `LC_NUMERIC=C`-guarded Verovio crops.
2. **Stage 1 (Context bundling, `scripts/ai_editorial_loop/context_bundle.py`):**
   - Builds per-system bundles with incoming musical state (clefs, key, meter, cross-bar ties), compact DSL + `@xml:id` digests, CAMAT/lint diagnostics, crops, and matching *Kritische Bemerkungen*.
3. **Stage 2 (Vision editing + deterministic gate loop):**
   - Vision agents inspect BSB facsimile vs Verovio render + context bundle and emit typed JSON patch ops or compact per-voice DSL replacements (`scripts/apply_system_edits.py`).
   - Every edit passes through `scripts/gate_check.py` (RELAX NG, `saxonche` Schematron + `LC_NUMERIC=C` reset, CAMAT consistency, `@accid.ges`, `musical_lint`, Verovio render).
4. **Stage 3 (Adversarial visual audit, assembly, rest polish & human review):**
   - Independent half-page visual audits verify every measure against the BSB facsimile; adjudicated fixes are applied and re-gated.
   - `scripts/assemble_work_mei.py` combines page MEIs into `01_scheidt_tabulatura_nova_final/*_corr.mei`, attaches header metadata and *Kritische Bemerkungen*, and regenerates `@accid.ges`.
   - `scripts/fix_rest_placements.py` runs the deterministic two-pass horizontal (`@ho`) and vertical (`@loc`) rest-placement pass, verified at zero SVG rest collisions.
   - `scripts/render_3pane_review.py` generates interactive MEI Review Workbench HTML dashboards (toggleable Stacked/Side-by-Side Facsimile + AI-Edited MEI + optional Raw OMR panes, System-Wide/Bars scope, syntax-highlighted MEI XML + live in-browser editing + unified-diff export), `scripts/refresh_editorial_reports.py` updates tracked consistency CSVs and provenance, and `scripts/build_site.py` builds the Verovio + MIDI playback web viewer.
