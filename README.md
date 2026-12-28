# DdT 1, Vol. 1 — Samuel Scheidt, *Tabulatura Nova*

This repository contains a work-in-progress scholarly MEI 5.1 edition of *Samuel Scheidts Tabulatura Nova* (originally Hamburg, 1624), edited by Max Seiffert and published in 1892 as volume 1 of the first series of *Denkmäler deutscher Tonkunst* (DdT).

The edition is organized as complete work-level MEI files. It begins with page-level optical music recognition (OMR) data from [musiconn.scoresearch](https://www.musiconn.de/services/musiconnscoresearch) and BSB measure-zone annotations (`bsb00023110`), refined against the [Bayerische Staatsbibliothek digital facsimile](https://www.digitale-sammlungen.de/en/view/bsb00023110) through an AI-assisted closed-loop editorial pipeline (deterministic Stage 0 pre-pass with neutral staff-ruler crops, multimodal vision editing, deterministic RELAX NG + Schematron + CAMAT + Verovio + optical notehead-position gates, blind independent visual audit, Verovio-guided rest-placement pass, hash-bound provenance tracking, and human 3-pane HTML review).

View it in the browser (with synchronized BSB facsimile and keyboard/organ MIDI playback): https://egorpol.github.io/DdT_1_vol_1/

## Edition at a glance

|                     |                                                                                                              |
| ------------------- | ------------------------------------------------------------------------------------------------------------ |
| Contents            | *Tabulatura Nova*, Parts I–III (keyboard/organ works in *Erster*, *Zweiter*, and *Dritter Theil*)            |
| Encoding            | MEI 5.1, Common Music Notation customization (`5.1+CMN`)                                                     |
| Editorial unit      | One MEI file per complete work                                                                               |
| Facsimile alignment | IIIF-linked surfaces with measure-level zones                                                                |
| Latest release      | [`0.1.0` (pre-release)](docs/release-notes/0.1.0.md) — 2026-12-28 (working `*_corr.mei` files, not finalized) |
| Current state       | All 46 of 46 numbered works (`57` of `57` SSWV works — 100% of Band 1: *Erster*, *Zweiter*, and *Dritter Theil* complete; `215` pages, `7,957` measures) assembled: `SSWV 108–110`, `SSWV 115–120`, and `SSWV 132` (`10` works) human-verified (`corrected`); `SSWV 102`–`107`, `SSWV 111`–`114`, `SSWV 121`–`131`, and `SSWV 133`–`158` (`47` works) AI-audited with gradual human proofreading ongoing. Priority-82 human print remediation applied (`82` bars corrected + `10` false alarms dismissed across `31` works) and pre-registered `120/120` blind spot-check passed on the `Clean 991` subset (`0` discrepancies, nominal 95% upper bound `2.47%`). |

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

Complete overview of all works in DdT Band 1 (*Samuel Scheidts Tabulatura Nova*, Parts I–III: 46 numbered items comprising `57` works, `SSWV 102–158`, transcribed from Max Seiffert's 1892 *Register* on BSB images `00019–00020`). The status describes the complete work-level file, not the presence or edit history of its individual source pages.

### *Erster Theil* (Part I)

Preceded by Scheidt's *Vorreden* (pp. 3–4, BSB `00023–00024`) and followed by *N.B. Über die »Imitatio Violistica«* (p. 84, BSB `00104`).

| Work           | Title                                                            | Catalogue     | Printed pages | BSB images    | Measures | MEI stem                    | Status                            |
| -------------- | ---------------------------------------------------------------- | ------------- | ------------: | ------------: | -------: | --------------------------- | --------------------------------- |
| Part I, No. 1  | *1. Cantio Sacra: Wir gläuben all' an einen Gott* (4 Verse)      | SSWV 102      |          5–10 | `00025–00030` |      248 | `part1_01_wir_glaeuben_all` | `ai-audited-pending-human-review`                       |
| Part I, No. 2  | *2. Fantasia super: Io son ferito lasso (Fuga quadruplici)*      | SSWV 103      |         11–15 | `00031–00035` |      165 | `part1_02_io_son_ferito`    | `ai-audited-pending-human-review`                       |
| Part I, No. 3  | *3. Cantio Sacra: Vater unser im Himmelreich* (9 Verse)          | SSWV 104      |         16–24 | `00036–00044` |      329 | `part1_03_vater_unser`      | `ai-audited-pending-human-review` |
| Part I, No. 4  | *4. Fantasia super: Ut, Re, Mi, Fa, Sol, La*                     | SSWV 105      |         25–32 | `00045–00052` |      383 | `part1_04_ut_re_mi_fa_sol_la` | `ai-audited-pending-human-review` |
| Part I, No. 5  | *5. Cantio Sacra: Warum betrübst du dich, mein Herz* (12 Verse)  | SSWV 106      |         33–39 | `00053–00059` |      277 | `part1_05_warum_betruebst_du_dich` | `ai-audited-pending-human-review` |
| Part I, No. 6  | *6. Passamezzo* (12 Variationen)                                 | SSWV 107      |         40–50 | `00060–00070` |      384 | `part1_06_passamezzo`       | `ai-audited-pending-human-review` |
| Part I, No. 7  | *7. Cantio Belgica: Wehe, Windgen, wehe* (12 Variationen)        | SSWV 108      |         51–55 | `00071–00075` |      152 | `part1_07_wehe_windgen_wehe` | `corrected`                       |
| Part I, No. 8  | *8. Courante*                                                    | SSWV 109      |            56 | `00076`       |       54 | `part1_08_courante`         | `corrected`                       |
| Part I, No. 9  | *9. Courante*                                                    | SSWV 110      |         57–58 | `00077–00078` |       77 | `part1_09_courante`         | `corrected`                       |
| Part I, No. 10 | *10. Cantio Belgica: Ach du feiner Reiter* (7 Variationen)       | SSWV 111      |         59–64 | `00079–00084` |      241 | `part1_10_ach_du_feiner_reiter` | `ai-audited-pending-human-review` |
| Part I, No. 11 | *11. Cantio Gallica: Est ce Mars* (10 Variationen)               | SSWV 112      |         65–70 | `00085–00090` |      193 | `part1_11_est_ce_mars`      | `ai-audited-pending-human-review` |
| Part I, No. 12 | *12. Psalmus: Da Jesus an dem Kreuze stund* (6 Verse)            | SSWV 113      |         71–73 | `00091–00093` |      193 | `part1_12_da_jesus_an_dem_kreuze` | `ai-audited-pending-human-review` |
| Part I, No. 13 | *13. Fantasia super: Ich ruf' zu dir, Herr Jesu Christ*          | SSWV 114      |         74–77 | `00094–00097` |      251 | `part1_13_ich_ruf_zu_dir`   | `ai-audited-pending-human-review` |
| Part I, No. 14.1 | *14.1. Canon contrarius in 5. Cantio sacra (Vater unser im Himmelreich)* | SSWV 115 | 78 | `00098` | 8 | `part1_14_canon_01` | `corrected` |
| Part I, No. 14.2 | *14.2. Canon contrarius in unisono. Cantio sacra (Gott der Vater wohn' uns bei)* | SSWV 116 | 78 | `00098` | 6 | `part1_14_canon_02` | `corrected` |
| Part I, No. 14.3 | *14.3. Canon contrarius in 5. Cantio sacra* | SSWV 117 | 78 | `00098` | 8 | `part1_14_canon_03` | `corrected` |
| Part I, No. 14.4 | *14.4. Canon in 5. Cantio sacra* | SSWV 118 | 78 | `00098` | 9 | `part1_14_canon_04` | `corrected` |
| Part I, No. 14.5 | *14.5. Canon super ut, re, mi, fa, sol, la* | SSWV 119 | 79 | `00099` | 36 | `part1_14_canon_05` | `corrected` |
| Part I, No. 14.6 | *14.6. Canon ad decimam ad Basin sine pausis. Cantio sacra (Es spricht der Unweisen Mund wohl)* | SSWV 120 | 80 | `00100` | 14 | `part1_14_canon_06` | `corrected` |
| Part I, No. 14.7 | *14.7. Canon modo superiori ad decimam sine pausis. Cantio sacra (Vater unser im Himmelreich)* | SSWV 121 | 80 | `00100` | 14 | `part1_14_canon_07` | `ai-audited-pending-human-review` |
| Part I, No. 14.8 | *14.8. Canon in unisono. Magnificat 8. Toni* | SSWV 122 | 81 | `00101` | 13 | `part1_14_canon_08` | `ai-audited-pending-human-review` |
| Part I, No. 14.9 | *14.9. Canon in 5. Magnificat 8. Toni* | SSWV 123 | 81 | `00101` | 12 | `part1_14_canon_09` | `ai-audited-pending-human-review` |
| Part I, No. 14.10 | *14.10. Canon contrarius in 5 (In te Domine speravi)* | SSWV 124 | 82 | `00102` | 6 | `part1_14_canon_10` | `ai-audited-pending-human-review` |
| Part I, No. 14.11 | *14.11. Canon in unisono. Hymnus: O Lux* | SSWV 125 | 82 | `00102` | 17 | `part1_14_canon_11` | `ai-audited-pending-human-review` |
| Part I, No. 14.12 | *14.12. Canon in unisono. Cantio sacra (Vater unser im Himmelreich)* | SSWV 126 | 83 | `00103` | 25 | `part1_14_canon_12` | `ai-audited-pending-human-review` |

### *Zweiter Theil* (Part II)

Preceded by *Pars Secunda Tabulaturae* title, *Dedicatio*, and *Vorrede* (pp. 85–88, BSB `00105–00108`).

| Work            | Title                                                                                   | Catalogue | Printed pages | BSB images    | Measures | MEI stem | Status    |
| --------------- | --------------------------------------------------------------------------------------- | --------- | ------------: | ------------: | -------: | -------- | --------- |
| Part II, No. 1  | *1. Fuga Contraria*                                                                     | SSWV 127  |         89–94 | `00109–00114` |      197 | `part2_01_fuga_contraria` | `ai-audited-pending-human-review` |
| Part II, No. 2  | *2. Echo ad manuale duplex, forte et lene* (incl. *Echo alio modo*, p. 97)              | SSWV 128  |         95–98 | `00115–00118` |      126 | `part2_02_echo_ad_manuale_duplex` | `ai-audited-pending-human-review` |
| Part II, No. 3  | *3. Fuga*                                                                               | SSWV 129  |        99–103 | `00119–00123` |      153 | `part2_03_fuga` | `ai-audited-pending-human-review` |
| Part II, No. 4  | *4. Cantio Sacra: Herzlich lieb hab' ich dich, o Herr!* (2 Verse)                       | SSWV 130  |       104–107 | `00124–00127` |      132 | `part2_04_herzlich_lieb` | `ai-audited-pending-human-review` |
| Part II, No. 5  | *5. Cantio Sacra: Christ lag in Todesbanden* (5 Verse)                                  | SSWV 131  |       108–114 | `00128–00134` |      371 | `part2_05_christ_lag_in_todesbanden` | `ai-audited-pending-human-review` |
| Part II, No. 6  | *6. Fantasia*                                                                           | SSWV 132  |       115–119 | `00135–00139` |      214 | `part2_06_fantasia` | `corrected` |
| Part II, No. 7  | *7. Hymnus: Christe, qui lux es et dies* (9 Verse)                                      | SSWV 133  |       120–125 | `00140–00145` |      278 | `part2_07_christe_qui_lux_es_et_dies` | `ai-audited-pending-human-review` |
| Part II, No. 8  | *8. Cantilena Anglica Fortunae* (5 Variationen)                                         | SSWV 134  |       126–128 | `00146–00148` |      122 | `part2_08_cantilena_anglica_fortunae` | `ai-audited-pending-human-review` |
| Part II, No. 9  | *9. Psalmus in die Nativitatis Christi: Gelobet seist du, Jesu Christ* (8 Verse)        | SSWV 135  |       129–134 | `00149–00154` |      246 | `part2_09_gelobet_seist_du_jesu_christ` | `ai-audited-pending-human-review` |
| Part II, No. 10 | *10. Allemande (Soll es sein)* (10 Variationen)                                         | SSWV 136  |       135–141 | `00155–00161` |      243 | `part2_10_allemande_soll_es_sein` | `ai-audited-pending-human-review` |
| Part II, No. 11 | *11. Allemande: Also geht's, also steht's* (7 Variationen)                              | SSWV 137  |       142–146 | `00162–00166` |      199 | `part2_11_allemande_also_gehts` | `ai-audited-pending-human-review` |
| Part II, No. 12 | *12. Toccata super: In te, Domine, speravi*                                             | SSWV 138  |       147–151 | `00167–00171` |      211 | `part2_12_toccata_in_te_domine_speravi` | `ai-audited-pending-human-review` |

### *Dritter Theil* (Part III)

Preceded by *III. et Ultima Pars Tabulaturae* title and *Vorreden* (pp. 153–156, BSB `00173–00176`) and followed by *An die Organisten* / *Angaben über Spielweise und Registrirung der Orgelstücke* (pp. 223–224, BSB `00243–00244`).

| Work             | Title                                                                                       | Catalogue | Printed pages | BSB images    | Measures | MEI stem | Status    |
| ---------------- | ------------------------------------------------------------------------------------------- | --------- | ------------: | ------------: | -------: | -------- | --------- |
| Part III, No. 1  | *1. Kyrie dominicale 4. Toni*                                                               | SSWV 139  |       157–161 | `00177–00181` |      180 | `part3_01_kyrie_dominicale` | `ai-audited-pending-human-review` |
| Part III, No. 2  | *2. Magnificat 1. Toni*                                                                     | SSWV 140  |       162–164 | `00182–00184` |      110 | `part3_02_magnificat_1_toni` | `ai-audited-pending-human-review` |
| Part III, No. 3  | *3. Magnificat 2. Toni*                                                                     | SSWV 141  |       165–167 | `00185–00187` |      105 | `part3_03_magnificat_2_toni` | `ai-audited-pending-human-review` |
| Part III, No. 4  | *4. Magnificat 3. Toni*                                                                     | SSWV 142  |       168–171 | `00188–00191` |      125 | `part3_04_magnificat_3_toni` | `ai-audited-pending-human-review` |
| Part III, No. 5  | *5. Magnificat 4. Toni*                                                                     | SSWV 143  |       172–174 | `00192–00194` |      114 | `part3_05_magnificat_4_toni` | `ai-audited-pending-human-review` |
| Part III, No. 6  | *6. Magnificat 5. Toni*                                                                     | SSWV 144  |       175–177 | `00195–00197` |       92 | `part3_06_magnificat_5_toni` | `ai-audited-pending-human-review` |
| Part III, No. 7  | *7. Magnificat 6. Toni*                                                                     | SSWV 145  |       178–180 | `00198–00200` |       98 | `part3_07_magnificat_6_toni` | `ai-audited-pending-human-review` |
| Part III, No. 8  | *8. Magnificat 7. Toni*                                                                     | SSWV 146  |       181–183 | `00201–00203` |      109 | `part3_08_magnificat_7_toni` | `ai-audited-pending-human-review` |
| Part III, No. 9  | *9. Magnificat 8. Toni*                                                                     | SSWV 147  |       184–187 | `00204–00207` |      147 | `part3_09_magnificat_8_toni` | `ai-audited-pending-human-review` |
| Part III, No. 10 | *10. Magnificat 9. Toni*                                                                    | SSWV 148  |       188–190 | `00208–00210` |       94 | `part3_10_magnificat_9_toni` | `ai-audited-pending-human-review` |
| Part III, No. 11 | *11. Hymnus de adventu Domini: Veni redemptor gentium* (5 Verse)                            | SSWV 149  |       191–193 | `00211–00213` |      115 | `part3_11_veni_redemptor_gentium` | `ai-audited-pending-human-review` |
| Part III, No. 12 | *12. Hymnus de nativitate Christi: A solis ortus cardine* (5 Verse)                         | SSWV 150  |       194–197 | `00214–00217` |      141 | `part3_12_a_solis_ortus_cardine` | `ai-audited-pending-human-review` |
| Part III, No. 13 | *13. Hymnus Tempore Quadragesimali: Christe, qui lux es et dies* (7 Verse)                  | SSWV 151  |       198–201 | `00218–00221` |      161 | `part3_13_christe_qui_lux_es_et_dies` | `ai-audited-pending-human-review` |
| Part III, No. 14 | *14. Hymnus de resurrectione Christi: Vita Sanctorum, Decus Angelorum* (5 Verse)            | SSWV 152  |       202–206 | `00222–00226` |      177 | `part3_14_vita_sanctorum_decus_angelorum` | `ai-audited-pending-human-review` |
| Part III, No. 15 | *15. Hymnus de sancto Spiritu: Veni Creator Spiritus* (3 Verse)                             | SSWV 153  |       207–209 | `00227–00229` |       91 | `part3_15_veni_creator_spiritus` | `ai-audited-pending-human-review` |
| Part III, No. 16 | *16. Hymnus de sancta Trinitate: O Lux beata Trinitas* (7 Verse)                            | SSWV 154  |       210–214 | `00230–00234` |      185 | `part3_16_o_lux_beata_trinitas` | `ai-audited-pending-human-review` |
| Part III, No. 17 | *17. Credo in unum Deum*                                                                    | SSWV 155  |       215–216 | `00235–00236` |       49 | `part3_17_credo_in_unum_deum` | `ai-audited-pending-human-review` |
| Part III, No. 18 | *18. Psalmus sub Communione: Jesus Christus, unser Heiland* (6 Verse)                       | SSWV 156  |       217–221 | `00237–00241` |      201 | `part3_18_jesus_christus_unser_heiland` | `ai-audited-pending-human-review` |
| Part III, No. 19 | *19. Modus ludendi pleno Organo pedaliter*                                                  | SSWV 157  |           222 | `00242`       |       33 | `part3_19_modus_ludendi_pleno_organo_pedaliter` | `ai-audited-pending-human-review` |
| Part III, No. 20 | *20. Modus pleno Organo pedaliter: Benedicamus*                                             | SSWV 158  |           223 | `00243`       |       23 | `part3_20_modus_pleno_organo_pedaliter_benedicamus` | `ai-audited-pending-human-review` |

Status terms are used as follows:

- `pending`: no complete work-level MEI has been assembled.
- `ai-audited-pending-human-review`: assembled work-level MEI verified through Stage 2 vision editing, Stage 3 independent visual audit, deterministic MEI/CAMAT/Verovio gates, and rest-placement optimization; human score and MIDI proofreading is in progress.
- `corrected`: human score proofreading and MIDI playback review against DdT 1892 and consistency checks are complete (`SSWV 108–110`, `SSWV 115–120`, `SSWV 132` verified by Egor Polyakov).
- `finalized`: metadata, editorial review, validation, and publication naming are complete.

The work lists in [`validation/`](validation/README.md) record the same terms in `editorial_status`, while [`validation/review_status.json`](validation/review_status.json) tracks hash-bound review tiers (`10` `human-sampled` / `corrected`, `47` `ai-audited`). Targeted optical/human print remediation (`82` verified bar corrections and `10` dismissed false alarms across `31` works, `183` recorded operations) and the pre-registered `120`-bar blind-then-reveal human spot-check on the `Clean 991` subset (`120/120` matching the 1892 print, `0` discrepancies, `0` C-clef discrepancies, nominal Clopper-Pearson upper 95% bound `2.47%`) are archived in [`validation/remediation/`](validation/remediation/) and cross-linked in the offline-verifiable provenance archive under [`validation/provenance/`](validation/provenance/).

## Repository contents

- [`01_scheidt_tabulatura_nova_final/`](01_scheidt_tabulatura_nova_final/) contains the combined work-level MEI editions (`*_corr.mei` while in editorial review) alongside their tracked `_consistency_report.csv` files.
- [`01_scheidt_tabulatura_nova_bsb00023110/`](01_scheidt_tabulatura_nova_bsb00023110/) preserves the page-level raw OMR MEI files and `*_measure_annotations.xml` measure-zone files (local `img/*.jpg` scans remain excluded from Git).
- [`edition.toml`](edition.toml) holds the volume configuration (edition metadata, BSB IIIF/scan prefixes, page offset, corpus paths, default staff roles, and Stage 0 defaults).
- [`docs/mei-encoding-profile.md`](docs/mei-encoding-profile.md) documents the MEI 5.1 CMN profile, two-staff keyboard MIDI setup, facsimile topology, and rest-placement conventions.
- [`docs/editorial-workflow.md`](docs/editorial-workflow.md) records the Stage 0–3 closed-loop AI editorial pipeline, assembly, and review workflow.
- [`docs/editorial-policy.md`](docs/editorial-policy.md) defines source relationships (`src.ddt1892`), *Kritische Bemerkungen* annotations, and notation conventions.
- [`docs/templates/mei-header-template.xml`](docs/templates/mei-header-template.xml) is the reusable publication header skeleton.
- [`docs/release-notes/0.1.0.md`](docs/release-notes/0.1.0.md) holds the `0.1.0` pre-release notes (contents, verification summary, and known limitations).
- [`validation/`](validation/README.md) holds the DdT 1 vol. 1 validation profile (`profile.json` `0.2.0`, `rules.py`), manifests (`works.json`, `editorial-works.json`, `site-works.json`, `editorial-reports.json`, `review_status.json`), tracked sparse overrides (`zone_overrides.json`, `alignment_overrides.json`), the complete transcription of Max Seiffert's 46 *Kritische Bemerkungen* (`kritische_bemerkungen.json`), the pre-registered H1–H5 benchmark protocol (`benchmark_protocol.json`), the Band 1 print-remediation and spot-check records (`remediation/`), and the tracked editorial provenance archive (`provenance/`).
- [`schemas/mei-CMN-5.1.rng`](schemas/mei-CMN-5.1.rng) is the pinned MEI 5.1 CMN schema for offline validation.
- [`scripts/`](scripts/) contains corpus validation and provenance tooling (`validate_corpus.py`, `refresh_editorial_reports.py`, `regenerate_accid_ges.py`, `musical_lint.py`, `export_provenance.py`, `build_review_status.py`), closed-loop AI editorial and finalization tools (`stage0_prepass.py`, `stage2_apply_and_gate.py`, `assemble_work_mei.py`, `finalize_work.py`, `edition_cli.py`, `fix_rest_placements.py`, `gate_check.py`, `render_3pane_review.py`, `review_server.py`, `build_spotcheck_ui.py`, `benchmark_h1_h5.py`, `ai_editorial_loop/`, `edition_pipeline/`, `workflows/`), and viewer build/check tooling (`build_site.py`, `check_site.py`, `update_verovio.py`).
- [`site/`](site/) is the web viewer (ported from `DdT_1_vol_11`): each assembled score rendered with Verovio 6.4.1 page by page beside its BSB facsimile page, with bidirectional measure-zone links, editorial notes, and keyboard/organ MIDI playback. `python scripts/build_site.py` assembles it in `_site/` (preview with `python -m http.server -d _site`); GitHub Pages publishes it from `main` at https://egorpol.github.io/DdT_1_vol_1/ (for example [Part I, No. 1, measure 1](https://egorpol.github.io/DdT_1_vol_1/#part1_01/1) or [Part I, No. 3, measure 22](https://egorpol.github.io/DdT_1_vol_1/#part1_03/22)). `python scripts/check_site.py _site <shot-dir>` verifies every page of every work and the MIDI player in headless Chromium (requires Playwright with Chromium, omitted from `requirements.txt` and CI; set `SITE_URL` to check the live deployed site).
- The viewer can play each work: tick **Playback** under Settings (off by default). Play starts at the pinned measure, else at the page on show; sounding notes are highlighted in the score and their measure on the facsimile, and both turn with the music. **Parts** provides mute switches, volume sliders, and sound selection per staff (e.g., **Upper staff (R.H.)** and **Lower staff (L.H.)** in two-staff keyboard works, per-voice open-score parts in the 3- and 4-staff canons of Part I, No. 14, and **Upper staff (R.H.)**, **Lower staff (L.H.)**, and **Pedal** in the 3-staff pedaliter works of Part III, Nos. 19–20) plus **All parts**, offering the encoded sound (**Church organ**, GM 19), **Harpsichord** (GM 6), and **Piano** (GM 0); sound choice is a remembered viewer preference only and leaves the MEI unchanged. **Tempo** scales playback from 25 % to 200 % (Space plays/pauses while Playback is enabled). Nothing loads until the first Play; player libraries (Tone.js, `@tonejs/midi`, `smplr`) and General MIDI samples (`FluidR3_GM`) load from jsDelivr on demand (Church organ 1.7 MB on Play; Harpsichord 1.4 MB and Piano 1.7 MB ask before downloading). Notes are scheduled 0.3 s ahead for smooth page turns.
- [`tests/`](tests/) contains the Python `pytest` suite and Node.js player contract tests (`tests/js/*.test.mjs`).
- [`CHANGELOG.md`](CHANGELOG.md) records notable changes; [`CITATION.cff`](CITATION.cff) holds citation metadata.

Shared `_consistency_report.csv` files beside all assembled scores are tracked in Git. Refresh them together with `LC_NUMERIC=C python scripts/refresh_editorial_reports.py`; [`validation/editorial-reports.json`](validation/editorial-reports.json) records the tested input/report SHA-256 hashes, CAMAT revision, and executed checks.

## Check and inspect locally

Use Python 3.12 or newer (install libxml2's `xmllint` and `librsvg2-bin` separately, plus Node.js 20+ for JS player tests). On hosts with comma-decimal locales (e.g. `de_DE.UTF-8`), run validation and rendering with `LC_NUMERIC=C` to prevent `saxonche` from mutating C-level numeric formatting before Verovio renders:

```sh
python -m pip install -r requirements.txt
LC_NUMERIC=C python -m pytest -q tests
node --test tests/js/*.test.mjs
python3 -S scripts/edition_cli.py status
python scripts/export_provenance.py --verify-offline
LC_NUMERIC=C python scripts/validate_corpus.py --mode review --manifest validation/editorial-works.json
LC_NUMERIC=C python scripts/refresh_editorial_reports.py
LC_NUMERIC=C python scripts/build_site.py
python -m http.server -d _site
```

Additional musical, rest-placement, and local proofreading tools:

- `LC_NUMERIC=C python scripts/musical_lint.py` lists notation suspects across assembled works.
- `LC_NUMERIC=C python scripts/regenerate_accid_ges.py --check` verifies gestural accidentals against CAMAT's resolution.
- `LC_NUMERIC=C python scripts/fix_rest_placements.py 01_scheidt_tabulatura_nova_final/*.mei` checks/optimizes vertical (`@loc`) and half-bar horizontal (`@ho`) rest placement.
- `python3 -S scripts/review_server.py` serves local Review Workbench v3 pages and verification/spot-check packets over `localhost` with autosave and decision persistence.

## Editorial approach

This is a faithful digital edition based on DdT 1892 (`src.ddt1892`), retaining Seiffert's two-staff keyboard layout, diplomatic 3-/4-staff open-score C-/F-clef notation (Part I, No. 14), 3-staff pedaliter scores (Part III, Nos. 19–20), mid-bar clef changes, beaming, and slurs. All 46 of Max Seiffert's *Kritische Bemerkungen* (DdT pp. XIV–XV, BSB images `00016`–`00017`) are transcribed in [`validation/kritische_bemerkungen.json`](validation/kritische_bemerkungen.json) and attached as `<annot type="editorial" label="source-reading" source="#src.ddt1892">` notes on the corresponding passages. Cut time (`¢`) is encoded as `<meterSig count="4" unit="2" sym="cut"/>`, common time (`C`) as `<meterSig count="4" unit="4" sym="common"/>`, full-measure silent voices as `<mRest/>`, and unprinted diplomatic rests as `<space/>` with `encoding-note` annotations. Each measure is linked via `@facs` to a unique zone on its corresponding BSB IIIF facsimile surface. Detailed implementation rules are recorded in [`docs/editorial-policy.md`](docs/editorial-policy.md) and [`docs/mei-encoding-profile.md`](docs/mei-encoding-profile.md).

## Contributors

Each MEI header records responsibilities in `titleStmt/respStmt`. MEI encoding and validation pipeline: CAMAT; automated vision-assisted OMR repair: CAMAT AI Editorial Loop.

| Contributor   | Role                                                                 |
| ------------- | -------------------------------------------------------------------- |
| Egor Polyakov | Editorial supervision, pipeline design, assembly, metadata, and review |

## Funding

Work on this corpus is funded by the German Research Foundation (DFG), programme Library and Information Services — E-Research Technologies (LIS), grant PF 669/18-1.

## Citation

Cite a versioned release, currently the [0.1.0 pre-release](docs/release-notes/0.1.0.md), and cite the underlying 1892 source edition separately. The same metadata are in [`CITATION.cff`](CITATION.cff); the [changelog](CHANGELOG.md) lists notable changes.

> Polyakov, Egor. *DdT 1, Vol. 1 — Samuel Scheidt, Tabulatura Nova*. Version 0.1.0 (pre-release). CAMAT Corpus Editions, 2026. https://github.com/egorpol/DdT_1_vol_1/releases/tag/v0.1.0.

> Samuel Scheidt. *Samuel Scheidts Tabulatura Nova*. Edited by Max Seiffert. *Denkmäler deutscher Tonkunst*, first series, vol. 1. Leipzig: Breitkopf & Härtel, 1892. Digitized by the Bayerische Staatsbibliothek as `bsb00023110`.

## License

Encodings, data, and documentation are licensed under [CC BY 4.0](LICENSES/CC-BY-4.0.txt); scripts, the viewer, and the validation rules under the [MIT License](LICENSES/MIT.txt). [`LICENSE.md`](LICENSE.md) lists which applies where and records third-party terms. The unchanged official MEI schema retains its upstream Educational Community License 2.0 notice. To cite the edition, use [`CITATION.cff`](CITATION.cff).

The viewer's player loads third-party code and sounds from jsDelivr when Play is first pressed; this repository copies none of them. The code is [Tone.js](https://github.com/Tonejs/Tone.js), [@tonejs/midi](https://github.com/Tonejs/Midi) and [smplr](https://github.com/danigb/smplr) (MIT). The sounds are FluidR3_GM by Frank Wen ([MIT](https://github.com/musescore/MuseScore/blob/main/share/sound/FluidR3Mono_License.md)), rendered as [midi-js-soundfonts](https://github.com/gleitz/midi-js-soundfonts) by Benjamin Gleitzman ([CC BY 3.0](https://creativecommons.org/licenses/by/3.0/us/)).

Third-party facsimile images are separate from the edition's licenses. The [BSB source record](https://www.digitale-sammlungen.de/en/view/bsb00023110) offers its digitization of the 1892 print under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/), as each MEI header records. The MEI files and web viewer link to these images on the BSB IIIF server; this repository does not copy them.
