# Licenses

- **MEI data and documentation** (`01_scheidt_tabulatura_nova_bsb00023110/` excluding ignored `img/`, `01_scheidt_tabulatura_nova_final/`, `validation/kritische_bemerkungen.json`, `docs/`, `README.md`, `CHANGELOG.md`, `CITATION.cff`): [Creative Commons Attribution 4.0 International](LICENSES/CC-BY-4.0.txt) (CC BY 4.0).
- **Code** (`scripts/`, `validation/*.py`, `validation/*.json` excluding transcriptions, `tests/`, `.github/`, `requirements.txt`, `pytest.ini`, and `site/`): [MIT License](LICENSES/MIT.txt).

Third-party material is not covered by these licenses:

- Bayerische Staatsbibliothek digital facsimile of the 1892 DdT print (`bsb00023110`), offered under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) as stated in the BSB IIIF manifest. The MEI files link to these images on the BSB IIIF server; this repository does not commit them (`01_scheidt_tabulatura_nova_bsb00023110/img/` is gitignored).
- The pinned MEI 5.1 CMN schema at [`schemas/mei-CMN-5.1.rng`](schemas/mei-CMN-5.1.rng) retains its upstream Educational Community License 2.0 notice.
- The initial OMR data came from [musiconn.scoresearch](https://www.musiconn.de/services/musiconnscoresearch). Its terms are not recorded here.
- The web viewer loads [Verovio](https://github.com/rism-digital/verovio) (LGPL-3.0) and, for playback, [Tone.js](https://github.com/Tonejs/Tone.js), [@tonejs/midi](https://github.com/Tonejs/Midi) and [smplr](https://github.com/danigb/smplr) (MIT) plus FluidR3_GM sounds by Frank Wen (MIT), rendered as [midi-js-soundfonts](https://github.com/gleitz/midi-js-soundfonts) (CC BY 3.0), from jsDelivr when opened; none is included.
