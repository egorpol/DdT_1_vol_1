# MEI 5.1 CMN Encoding Profile — DdT 1, Vol. 1

- **MEI version:** `meiversion="5.1+CMN"`, validated offline against `schemas/mei-CMN-5.1.rng` (SHA-256 `f6440d5eb59c3e903f2a7a64ea26518646186f8449b86096106846a269eb354b`) and its embedded Schematron rules.
- **Persistent IDs:** All addressable release events listed in `validation/profile.json` carry unique XML NCName `@xml:id` values.
- **Facsimile topology:** Each printed page has one `<surface>` linked to the BSB IIIF canvas (`https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023110/canvas/<n>`) and graphic (`https://api.digitale-sammlungen.de/iiif/image/v2/bsb00023110_<img5>/full/<w>,/0/default.jpg`); each `<measure>` links via `@facs="#zone_..."` to a unique `<zone type="measure">` on its active surface.
- **Gestural accidentals:** `@accid.ges` is derived deterministically from written notation via `scripts/regenerate_accid_ges.py`.
- **Two-staff keyboard layout & MIDI:** Staff `1` (`organ_upper`, default `G2`, `<instrDef midi.channel="0" midi.instrnum="19"/>`), Staff `2` (`organ_lower`, default `F4`, `<instrDef midi.channel="1" midi.instrnum="19"/>`), with mid-measure `<clef>` elements where DdT switches clefs (e.g. `G2`, `F4`, `C3`, `C4`).
