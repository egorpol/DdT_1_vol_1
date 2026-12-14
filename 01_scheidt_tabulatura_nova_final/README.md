# Assembled Work-Level MEI Editions

Combined work-level MEI 5.1 CMN editions (`*_corr.mei` while in editorial review, `*.mei` once finalized) and their tracked `_consistency_report.csv` reports live here.

Currently assembled works (*Erster Theil*):

- [`part1_01_wir_glaeuben_all_corr.mei`](part1_01_wir_glaeuben_all_corr.mei) — *1. Cantio Sacra: Wir gläuben all' an einen Gott* (SSWV 102, DdT pp. 5–10, BSB images `00025–00030`, 248 measures) and [`part1_01_wir_glaeuben_all_corr_consistency_report.csv`](part1_01_wir_glaeuben_all_corr_consistency_report.csv)
- [`part1_02_io_son_ferito_corr.mei`](part1_02_io_son_ferito_corr.mei) — *2. Fantasia super: Io son ferito lasso (Fuga quadruplici)* (SSWV 103, DdT pp. 11–15, BSB images `00031–00035`, 165 measures) and [`part1_02_io_son_ferito_corr_consistency_report.csv`](part1_02_io_son_ferito_corr_consistency_report.csv)
- [`part1_03_vater_unser_corr.mei`](part1_03_vater_unser_corr.mei) — *3. Cantio Sacra: Vater unser im Himmelreich* (SSWV 104, DdT pp. 16–24, BSB images `00036–00044`, 329 measures) and [`part1_03_vater_unser_corr_consistency_report.csv`](part1_03_vater_unser_corr_consistency_report.csv)

Refresh all consistency reports and provenance (`validation/editorial-reports.json`) together with:

```sh
LC_NUMERIC=C python scripts/refresh_editorial_reports.py
```
