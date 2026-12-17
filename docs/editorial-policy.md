# Editorial Policy — DdT 1, Vol. 1 (Scheidt, *Tabulatura Nova*)

- **Base text (`src.ddt1892`):** Faithful encoding of Max Seiffert's 1892 *Denkmäler deutscher Tonkunst* vol. 1 edition (`bsb00023110`).
- **Critical remarks:** Seiffert's 46 *Kritische Bemerkungen* (`00016`–`00017`, transcribed in `validation/kritische_bemerkungen.json`) are attached as `<annot type="editorial" label="source-reading" source="#src.ddt1892" ...>` notes documenting the 1624 reading / Seiffert's emendation without silently altering the printed 1892 score unless explicitly documented as a `source-supported-emendation`.
- **Notation conventions:**
  - Cut time (`¢` with breve measures) uses `<meterSig count="4" unit="2" sym="cut"/>` (never `form="sym"`).
  - Common time (`C`) uses `<meterSig count="4" unit="4" sym="common"/>`.
  - Staff 2 layers are normalized from OMR `5–8` to `1–4`.
  - Full-measure silent voices (whether whole-staff or polyphonic layers) use `<mRest/>` so Verovio centers them automatically, preserving stacked 2-voice `<mRest/>` layers when printed (`loc="8"` / `loc="2"` so both sit inside the staff).
  - Rest placement (`scripts/fix_rest_placements.py`): polyphonic `<rest>` / `<mRest/>` elements receive clef-independent `@loc` values via collision-checked Verovio SVG geometry (tracking voice register, consecutive rests, and incoming cross-staff voices while preserving hand-authored `@ploc`/`@oloc` and cross-staff `@staff` rests); `4/2` half-bar rests (`<rest dur="1"/>`) receive visual `@ho` horizontal centering when another voice moves inside that half-bar (matching Breitkopf & Härtel's 1892 engraving without altering rhythmic onsets), while `4/4` half rests stay aligned to their rhythmic beat onset.
  - Cross-staff passages printed on the opposite staff (e.g., low Alto engraved on the bass staff) are encoded diplomatically with MEI `@staff` and `@stem.dir` while preserving 4-voice layer structure.
  - Unprinted diplomatic rests are encoded as `<space/>` accompanied by `<annot type="editorial" label="encoding-note">`.
- **Responsibility:** AI-assisted OMR repair and human verification are tracked separately in `<respStmt>` and `<revisionDesc>`.
