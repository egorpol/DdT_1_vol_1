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
   - `scripts/render_3pane_review.py` generates offline interactive MEI Review Workbench (v3) HTML dashboards (toggleable Stacked/Side-by-Side Facsimile + interactive Verovio SVG + optional Raw OMR panes, System-Wide/Bars scope, full-element MEI XML hover/click sync, mei-friend-style facsimile bounding-box editor across system strips and full-page view, live MEI XML editing, and unified-diff/JSON export; `scripts/apply_review_exports.py` applies exported MEI/zone edits and optional `validation/zone_overrides.json` transactionally), `scripts/refresh_editorial_reports.py` updates tracked consistency CSVs and provenance, and `scripts/build_site.py` builds the Verovio + MIDI playback web viewer.

## Reviewing a Page (Review Workbench v3)

From the repository root, serve the repository with
`.venv/bin/python -m http.server 8000` and open the review HTML at
`http://localhost:8000/<path-to-review.html>`. The workbench also opens directly
via `file://`, where browser rules for `localStorage` vary. Autosaves belong to
the browser profile and origin, so use the same host and port when reopening a
session. Export JSON to move a review between origins or browsers.

Grade systems and bars independently, add notes, and use **Edit MEI** or
**Edit System MEI** for XML fixes. Use the **▶** buttons on any system strip or
measure card (or press `Space` on the active card) for offline Web Audio
playback with live per-note SVG and facsimile highlighting; click `♪ 1×` to
adjust speed (`0.5×`–`2×`), switch **Organ / Harpsichord** timbre, toggle
**Loop**, or mute individual staves. Resolve overlapping system and bar XML edits
before applying. In **Edit Boxes**, select a box before dragging its body,
drag a handle to resize, or use **Draw Zone** and link the new box to a measure.
Check the unlinked and unused counts before exporting. The notation preview
reflects the last CLI render, and the edited XML is available in its drawer.

Click **Export JSON** and place the download where the CLI can read it. Open
**Review Output** to copy the commands for the current page. For example, from
the repository root:

```bash
LC_NUMERIC=C MPLCONFIGDIR=.venv/.mplconfig .venv/bin/python scripts/apply_review_exports.py \
  --review-json review.json --mei page.mei --dry-run --zone-overrides validation/zone_overrides.json
```

A dry run validates the proposed result without writing the MEI or overrides.
After validation, use `--out trial.mei` for a separate result or `--in-place`
to update the source. When committing, `--zone-overrides
validation/zone_overrides.json` also records zone changes for future Stage 0
runs. Re-run the copied `render_3pane_review.py` command with the resulting
MEI to refresh the notation and changed facsimile crops. For an assembled
work, the render command uses `--work-mei` and `--work-page` in place of
`--stage0-dir`, `--edited-mei`, and the page or unit selector.
