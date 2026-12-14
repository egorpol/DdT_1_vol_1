# DdT 1, Vol. 1 — Samuel Scheidt, *Tabulatura Nova*

This repository contains a work-in-progress scholarly MEI 5.1 edition of *Samuel Scheidts Tabulatura Nova* (originally Hamburg, 1624), edited by Max Seiffert and published in 1892 as volume 1 of the first series of *Denkmäler deutscher Tonkunst* (DdT).

The edition is organized as complete work-level MEI files. It begins with page-level optical music recognition (OMR) data from [musiconn.scoresearch](https://www.musiconn.de/services/musiconnscoresearch) and BSB measure-zone annotations (`bsb00023110`), refined against the [Bayerische Staatsbibliothek digital facsimile](https://www.digitale-sammlungen.de/en/view/bsb00023110) through an AI-assisted closed-loop editorial pipeline (deterministic Stage 0 pre-pass, multimodal vision editing, deterministic RELAX NG + Schematron + CAMAT + Verovio gate, independent visual audit, Verovio-guided rest-placement pass, and human 3-pane HTML review).

View it in the browser (with synchronized BSB facsimile and keyboard/organ MIDI playback): https://egorpol.github.io/DdT_1_vol_1/

## Edition at a glance

|                     |                                                                                                              |
| ------------------- | ------------------------------------------------------------------------------------------------------------ |
| Contents            | *Tabulatura Nova*, Parts I–III (keyboard/organ works in *Erster*, *Zweiter*, and *Dritter Theil*)            |
| Encoding            | MEI 5.1, Common Music Notation customization (`5.1+CMN`)                                                     |
| Editorial unit      | One MEI file per complete work                                                                               |
| Facsimile alignment | IIIF-linked surfaces with measure-level zones                                                                |
| Current state       | 3 works in *Erster Theil* assembled and AI-audited (`SSWV 102`, `SSWV 103`, `SSWV 104`); remaining works pending |

## Source edition

| Field                 | Description                                                                                      |
| --------------------- | ------------------------------------------------------------------------------------------------ |
| Title                 | *Samuel Scheidts Tabulatura Nova*                                                                |
| Series                | *Denkmäler deutscher Tonkunst*, first series, vol. 1                                             |
| Composer              | Samuel Scheidt ([GND 118754394](https://d-nb.info/gnd/118754394))                                |
| Editor                | Max Seiffert ([GND 117466506](https://d-nb.info/gnd/117466506))                                  |
| Publication           | Leipzig: Breitkopf & Härtel, 1892                                                                |
| Holding institution   | Bayerische Staatsbibliothek, München                                                             |
| Shelfmark             | `2 Mus.pr. 3951-1`                                                                               |
| Persistent identifier | [urn:nbn:de:bvb:12-bsb00023110-0](https://mdz-nbn-resolving.de/urn:nbn:de:bvb:12-bsb00023110-0)  |
| Digital facsimile     | [Bayerische Staatsbibliothek](https://www.digitale-sammlungen.de/en/view/bsb00023110)            |
| IIIF manifest         | [bsb00023110](https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023110/manifest)      |
| Facsimile license     | [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)                            |

Printed page = BSB image number − 20 (image `00025` is printed p. 5; front matter including Seiffert's *Vorwort* and *Kritische Bemerkungen* occupies images `00001–00024`).

## Corpus contents

The status describes the complete work-level file, not the presence or edit history of its individual source pages.

| Work         | Title                                                            | Catalogue | Printed pages | BSB images    | Measures | MEI stem                       | Status                           |
| ------------ | ---------------------------------------------------------------- | --------- | ------------: | ------------: | -------: | ------------------------------ | -------------------------------- |
| Part I, No. 1 | *1. Cantio Sacra: Wir gläuben all' an einen Gott*               | SSWV 102  |          5–10 | `00025–00030` |      248 | `part1_01_wir_glaeuben_all`    | `ai-audited-pending-human-review` |
| Part I, No. 2 | *2. Fantasia super: Io son ferito lasso (Fuga quadruplici)*     | SSWV 103  |         11–15 | `00031–00035` |      165 | `part1_02_io_son_ferito`       | `ai-audited-pending-human-review` |
| Part I, No. 3 | *3. Cantio Sacra: Vater unser im Himmelreich*                   | SSWV 104  |         16–24 | `00036–00044` |      329 | `part1_03_vater_unser`         | `ai-audited-pending-human-review` |

Status terms are used as follows:

- `pending`: no complete work-level MEI has been assembled.
- `ai-audited-pending-human-review`: assembled work-level MEI verified through Stage 2 vision editing, Stage 3 independent visual audit, deterministic MEI/CAMAT/Verovio gates, and rest-placement optimization; human proofreading/grading is in progress (`SSWV 102` human-graded `240/248` Pass / `8` Minor / `0` Major prior to the rest-placement pass; `SSWV 103` and `SSWV 104` under human review).
- `corrected`: human review against DdT 1892 and consistency checks are complete.
- `finalized`: metadata, editorial review, validation, and publication naming are complete.

The work lists in [`validation/`](validation/README.md) record the same terms in `editorial_status`. Remaining works in *Erster*, *Zweiter*, and *Dritter Theil* (211 annotated source pages in total) will be added to this table as they are assembled.

## Repository contents

- [`01_scheidt_tabulatura_nova_final/`](01_scheidt_tabulatura_nova_final/) contains the combined work-level MEI editions (`*_corr.mei` while in editorial review) alongside their tracked `_consistency_report.csv` files.
- [`01_scheidt_tabulatura_nova_bsb00023110/`](01_scheidt_tabulatura_nova_bsb00023110/) preserves the page-level raw OMR MEI files and `*_measure_annotations.xml` measure-zone files (local `img/*.jpg` scans remain excluded from Git).
- [`docs/mei-encoding-profile.md`](docs/mei-encoding-profile.md) documents the MEI 5.1 CMN profile, two-staff keyboard MIDI setup, facsimile topology, and rest-placement conventions.
- [`docs/editorial-workflow.md`](docs/editorial-workflow.md) records the Stage 0–3 closed-loop AI editorial pipeline, assembly, and review workflow.
- [`docs/editorial-policy.md`](docs/editorial-policy.md) defines source relationships (`src.ddt1892`), *Kritische Bemerkungen* annotations, and notation conventions.
- [`docs/templates/mei-header-template.xml`](docs/templates/mei-header-template.xml) is the reusable publication header skeleton.
- [`validation/`](validation/README.md) holds the DdT 1 vol. 1 validation profile (`profile.json`, `rules.py`, `works.json`, `editorial-works.json`, `editorial-reports.json`) and the complete transcription of Max Seiffert's 46 *Kritische Bemerkungen* (`kritische_bemerkungen.json`).
- [`schemas/mei-CMN-5.1.rng`](schemas/mei-CMN-5.1.rng) is the pinned MEI 5.1 CMN schema for offline validation.
- [`scripts/`](scripts/) contains corpus validation (`validate_corpus.py`, `refresh_editorial_reports.py`, `regenerate_accid_ges.py`, `musical_lint.py`), closed-loop AI editorial tools (`stage0_prepass.py`, `stage2_apply_and_gate.py`, `assemble_work_mei.py`, `fix_rest_placements.py`, `gate_check.py`, `render_3pane_review.py`, `ai_editorial_loop/`), and viewer build/check tooling (`build_site.py`, `check_site.py`, `update_verovio.py`).
- [`site/`](site/) is the web viewer (ported from `DdT_1_vol_11`): each assembled score rendered with Verovio 6.4.1 page by page beside its BSB facsimile page, with bidirectional measure-zone links, editorial notes, and keyboard/organ MIDI playback. `python scripts/build_site.py` assembles it in `_site/` (preview with `python -m http.server -d _site`); GitHub Pages publishes it from `main` at https://egorpol.github.io/DdT_1_vol_1/ (for example [Part I, No. 1, measure 1](https://egorpol.github.io/DdT_1_vol_1/#part1_01/1) or [Part I, No. 3, measure 22](https://egorpol.github.io/DdT_1_vol_1/#part1_03/22)). `python scripts/check_site.py _site <shot-dir>` verifies every page of every work and the MIDI player in headless Chromium (requires Playwright with Chromium, omitted from `requirements.txt` and CI; set `SITE_URL` to check the live deployed site).
- The viewer can play each work: tick **Playback** under Settings (off by default). Play starts at the pinned measure, else at the page on show; sounding notes are highlighted in the score and their measure on the facsimile, and both turn with the music. **Parts** provides mute switches, volume sliders, and sound selection per staff (**Upper staff (R.H.)** and **Lower staff (L.H.)**) plus **All parts**, offering the encoded sound (**Church organ**, GM 19), **Harpsichord** (GM 6), and **Piano** (GM 0); sound choice is a remembered viewer preference only and leaves the MEI unchanged. **Tempo** scales playback from 25 % to 200 % (Space plays/pauses while Playback is enabled). Nothing loads until the first Play; player libraries (Tone.js, `@tonejs/midi`, `smplr`) and General MIDI samples (`FluidR3_GM`) load from jsDelivr on demand (Church organ 1.7 MB on Play; Harpsichord 1.4 MB and Piano 1.7 MB ask before downloading). Notes are scheduled 0.3 s ahead for smooth page turns.
- [`tests/`](tests/) contains the Python `pytest` suite and Node.js player contract tests (`tests/js/*.test.mjs`).
- [`CHANGELOG.md`](CHANGELOG.md) records notable changes; [`CITATION.cff`](CITATION.cff) holds citation metadata.

Shared `_consistency_report.csv` files beside all assembled scores are tracked in Git. Refresh them together with `LC_NUMERIC=C python scripts/refresh_editorial_reports.py`; [`validation/editorial-reports.json`](validation/editorial-reports.json) records the tested input/report SHA-256 hashes, CAMAT revision, and executed checks.

## Check and inspect locally

Use Python 3.12 or newer (install libxml2's `xmllint` and `librsvg2-bin` separately, plus Node.js 20+ for JS player tests). On hosts with comma-decimal locales (e.g. `de_DE.UTF-8`), run validation and rendering with `LC_NUMERIC=C` to prevent `saxonche` from mutating C-level numeric formatting before Verovio renders:

```sh
python -m pip install -r requirements.txt
LC_NUMERIC=C python -m pytest -q tests
node --test tests/js/*.test.mjs
LC_NUMERIC=C python scripts/validate_corpus.py --mode review --manifest validation/editorial-works.json
LC_NUMERIC=C python scripts/refresh_editorial_reports.py
LC_NUMERIC=C python scripts/build_site.py
python -m http.server -d _site
```

Additional musical and rest-placement checks:

- `LC_NUMERIC=C python scripts/musical_lint.py` lists notation suspects across assembled works.
- `LC_NUMERIC=C python scripts/regenerate_accid_ges.py --check` verifies gestural accidentals against CAMAT's resolution.
- `LC_NUMERIC=C python scripts/fix_rest_placements.py 01_scheidt_tabulatura_nova_final/*.mei` checks/optimizes vertical (`@loc`) and half-bar horizontal (`@ho`) rest placement.

## Editorial approach

This is a faithful digital edition based on DdT 1892 (`src.ddt1892`), retaining Seiffert's two-staff keyboard layout, mid-bar clef changes, beaming, and slurs. All 46 of Max Seiffert's *Kritische Bemerkungen* (DdT pp. XIV–XV, BSB images `00016`–`00017`) are transcribed in [`validation/kritische_bemerkungen.json`](validation/kritische_bemerkungen.json) and attached as `<annot type="editorial" label="source-reading" source="#src.ddt1892">` notes on the corresponding passages. Cut time (`¢`) is encoded as `<meterSig count="4" unit="2" sym="cut"/>`, common time (`C`) as `<meterSig count="4" unit="4" sym="common"/>`, full-measure silent voices as `<mRest/>`, and unprinted diplomatic rests as `<space/>` with `encoding-note` annotations. Each measure is linked via `@facs` to a unique zone on its corresponding BSB IIIF facsimile surface. Detailed implementation rules are recorded in [`docs/editorial-policy.md`](docs/editorial-policy.md) and [`docs/mei-encoding-profile.md`](docs/mei-encoding-profile.md).

## Contributors

Each MEI header records responsibilities in `titleStmt/respStmt`. MEI encoding and validation pipeline: CAMAT; automated vision-assisted OMR repair: CAMAT AI Editorial Loop.

| Contributor   | Role                                                                 |
| ------------- | -------------------------------------------------------------------- |
| Egor Polyakov | Editorial supervision, pipeline design, assembly, metadata, and review |

## Funding

Work on this corpus is funded by the German Research Foundation (DFG), programme Library and Information Services — E-Research Technologies (LIS), grant PF 669/18-1.

## Citation

Cite this repository as a work in progress, and cite the underlying 1892 source edition separately. The same metadata are in [`CITATION.cff`](CITATION.cff); the [changelog](CHANGELOG.md) lists notable changes.

> Polyakov, Egor. *DdT 1, Vol. 1 — Samuel Scheidt, Tabulatura Nova*. Work in progress. CAMAT Corpus Editions, 2026. https://github.com/egorpol/DdT_1_vol_1.

> Samuel Scheidt. *Samuel Scheidts Tabulatura Nova*. Edited by Max Seiffert. *Denkmäler deutscher Tonkunst*, first series, vol. 1. Leipzig: Breitkopf & Härtel, 1892. Digitized by the Bayerische Staatsbibliothek as `bsb00023110`.

## License

Encodings, data, and documentation are licensed under [CC BY 4.0](LICENSES/CC-BY-4.0.txt); scripts, the viewer, and the validation rules under the [MIT License](LICENSES/MIT.txt). [`LICENSE.md`](LICENSE.md) lists which applies where and records third-party terms. The unchanged official MEI schema retains its upstream Educational Community License 2.0 notice. To cite the edition, use [`CITATION.cff`](CITATION.cff).

The viewer's player loads third-party code and sounds from jsDelivr when Play is first pressed; this repository copies none of them. The code is [Tone.js](https://github.com/Tonejs/Tone.js), [@tonejs/midi](https://github.com/Tonejs/Midi) and [smplr](https://github.com/danigb/smplr) (MIT). The sounds are FluidR3_GM by Frank Wen ([MIT](https://github.com/musescore/MuseScore/blob/main/share/sound/FluidR3Mono_License.md)), rendered as [midi-js-soundfonts](https://github.com/gleitz/midi-js-soundfonts) by Benjamin Gleitzman ([CC BY 3.0](https://creativecommons.org/licenses/by/3.0/us/)).

Third-party facsimile images are separate from the edition's licenses. The [BSB source record](https://www.digitale-sammlungen.de/en/view/bsb00023110) offers its digitization of the 1892 print under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/), as each MEI header records. The MEI files and web viewer link to these images on the BSB IIIF server; this repository does not copy them.
