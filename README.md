# DdT 1, Vol. 1 — Samuel Scheidt, *Tabulatura Nova*

This repository contains an AI-assisted scholarly MEI 5.1 edition of *Samuel Scheidts Tabulatura Nova* (originally Hamburg, 1624), edited by Max Seiffert and published in 1892 as volume 1 of the first series of *Denkmäler deutscher Tonkunst* (DdT).

The edition begins with page-level OMR encodings from [musiconn.scoresearch](https://www.musiconn.de/services/musiconnscoresearch) and BSB measure-zone annotations (`bsb00023110`), refined through a closed-loop AI editorial pipeline (deterministic Stage 0 pre-pass -> multimodal vision editing -> deterministic RELAX NG + Schematron + CAMAT + Verovio gate -> independent critic/audit -> human 3-pane HTML benchmark grading).

## Source edition

| Field                 | Description |
| --------------------- | ----------- |
| Title                 | *Samuel Scheidts Tabulatura Nova* |
| Series                | *Denkmäler deutscher Tonkunst*, first series, vol. 1 |
| Composer              | [Samuel Scheidt](https://d-nb.info/gnd/118754394) (1587–1654, GND `118754394`) |
| Editor                | [Max Seiffert](https://d-nb.info/gnd/117466506) (1868–1948, GND `117466506`) |
| Publication           | Leipzig: Breitkopf & Härtel, 1892 |
| Holding institution   | Bayerische Staatsbibliothek, München |
| Shelfmark             | `2 Mus.pr. 3951-1` |
| Persistent identifier | [urn:nbn:de:bvb:12-bsb00023110-0](https://mdz-nbn-resolving.de/urn:nbn:de:bvb:12-bsb00023110-0) |
| Digital facsimile     | [Bayerische Staatsbibliothek](https://www.digitale-sammlungen.de/en/view/bsb00023110) |
| IIIF manifest         | [bsb00023110](https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023110/manifest) |
| Facsimile license     | [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) |

Printed page = BSB image number − 20 (image `00025` is printed p. 5; front matter including Seiffert's *Vorwort* and *Kritische Bemerkungen* occupies images `00001–00024`).

## Pilot A

- **Work:** *Erster Theil — 1. Cantio Sacra: Wir gläuben all' an einen Gott* (SSWV 102)
- **Pages:** Printed pp. 5–10 (BSB images `bsb00023110_00025` – `bsb00023110_00030`), 248 measures across 47 zone-systems (0 measure/zone mismatches):
  - `1. Versus. Choralis in Cantu.` (`00025` mm. 1–34 + `00026` mm. 1–5) in cut time (`4/2`, `sym="cut"`)
  - `2. Versus. Choralis in Cantu.` (`00026` mm. 6–50 + `00027` mm. 1–18) in common time (`4/4`, `sym="common"`)
  - `3. Versus. Choralis in Tenore.` (`00027` mm. 19–45 + `00028` mm. 1–44) in common time (`4/4`, `sym="common"`)
  - `4. Versus. Choralis in Basso.` (`00029` mm. 1–43 + `00030` mm. 1–32) in common time (`4/4`, `sym="common"`)
- **Benchmark checkpoint:** Page 1 (`00025`, 34 bars, 7 systems) graded exhaustively in the 3-pane HTML benchmark reviewer (`Facsimile | Raw OMR | AI-Edited MEI`) before scaling to pp. 6–10 and mismatch-page stress tests.

## Editorial & Encoding Conventions

- **Base text:** Faithful digital transcription of DdT 1892 (`src.ddt1892`), with all 46 of Max Seiffert's *Kritische Bemerkungen* (`00016`–`00017`) transcribed in [`validation/kritische_bemerkungen.json`](validation/kritische_bemerkungen.json) (`23 + 10 + 13 = 46`).
- **Cut time:** Encoded as `<meterSig count="4" unit="2" sym="cut"/>` (never `form="sym"`).
- **Staff 2 layer numbering:** Normalized from raw OMR `5–8` to `1–4`.
- **Silent measures/layers:** `<mRest/>` for whole-staff silent bars; `<rest dur="breve"/>` for polyphonic silent layers in `4/2`.
- **Locale safety:** Every Verovio render and validation runner enforces `LC_NUMERIC=C` (mitigating `saxonche.PySaxonProcessor()` C-locale mutation on `de_DE.UTF-8` hosts).

## Repository structure

- [`01_scheidt_tabulatura_nova_bsb00023110/`](01_scheidt_tabulatura_nova_bsb00023110/): Raw page-level OMR MEI files and `*_measure_annotations.xml` (local `img/*.jpg` is gitignored).
- [`01_scheidt_tabulatura_nova_final/`](01_scheidt_tabulatura_nova_final/): Combined work-level MEI editions and tracked consistency reports.
- [`scripts/stage0_prepass.py`](scripts/stage0_prepass.py): Deterministic Stage 0 layout/meter/layer pre-pass and crop generator.
- [`scripts/ai_editorial_loop/`](scripts/ai_editorial_loop/): Closed-loop AI editorial tooling — typed JSON patch applier, compact voice DSL parser/compiler, deterministic multi-gate checker, per-system context bundle builder, and 3-pane HTML review generator.
- [`validation/`](validation/): DdT 1 vol. 1 validation profile (`profile.json`, `rules.py`, `works.json`, `editorial-works.json`, `kritische_bemerkungen.json`).
- [`site/`](site/): Verovio 6.4.1 web viewer + keyboard/organ MIDI player (`player.js`, `sound-choice.js`, `tempo-map.js`).
- [`schemas/mei-CMN-5.1.rng`](schemas/mei-CMN-5.1.rng): Pinned MEI 5.1 CMN schema.
- [`tests/`](tests/): Full `pytest` suite covering validation rules, musical lint, `@accid.ges`, Stage 0, DSL/patch ops, deterministic gate, and 3-pane review generation.

## Local usage

```sh
# Run test suite
.venv/bin/python -m pytest -q tests

# Run Stage 0 deterministic pre-pass on Pilot A (00025–00030)
.venv/bin/python scripts/stage0_prepass.py --pages 25-30 --out validation/runs/pilot_a/stage0

# Run deterministic gate on a Stage 0 / edited page MEI
.venv/bin/python scripts/gate_check.py validation/runs/pilot_a/stage0/mei/bsb00023110_00025_stage0.mei

# Build 3-pane HTML benchmark review
.venv/bin/python scripts/render_3pane_review.py \
  --page 25 \
  --stage0-dir validation/runs/pilot_a/stage0 \
  --edited-mei validation/runs/pilot_a/stage0/mei/bsb00023110_00025_stage0.mei \
  --out validation/runs/pilot_a/review_00025.html
```

## License

MEI data and documentation are released under [CC BY 4.0](LICENSES/CC-BY-4.0.txt); project code under [MIT](LICENSES/MIT.txt). See [`LICENSE.md`](LICENSE.md) for details and third-party terms.
