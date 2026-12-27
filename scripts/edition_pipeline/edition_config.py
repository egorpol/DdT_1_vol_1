"""Volume settings shared by the editorial pipeline and its command-line tools."""
from __future__ import annotations

import math
import re
import tomllib
from dataclasses import dataclass, fields, replace
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Edition:
    id: str = "DdT_1_vol_1"
    title: str = "Tabulatura Nova"
    display_name: str = "Samuel Scheidt · Tabulatura Nova (DdT 1, vol. 1, BSB bsb00023110)"
    composer: str = "Samuel Scheidt"
    source_label: str = "DdT Vol. 1, ed. Max Seiffert, 1892, BSB bsb00023110"
    base_source_id: str = "src.ddt1892"
    base_source_urn: str = "urn:nbn:de:bvb:12-bsb00023110-0"


@dataclass(frozen=True)
class Source:
    scan_prefix: str = "bsb00023110"
    page_digits: int = 5
    page_offset: int = 20
    iiif_canvas_prefix: str = "https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023110/canvas/"
    iiif_image_prefix: str = "https://api.digitale-sammlungen.de/iiif/image/v2/"
    image_ext: str = ".jpg"


@dataclass(frozen=True)
class Paths:
    corpus_dir: str = "01_scheidt_tabulatura_nova_bsb00023110"
    img_subdir: str = "img"
    final_dir: str = "01_scheidt_tabulatura_nova_final"
    zone_overrides: str = "validation/zone_overrides.json"
    alignment_overrides: str = "validation/alignment_overrides.json"
    kritische_bemerkungen: str = "validation/kritische_bemerkungen.json"
    works_manifest: str = "validation/works.json"
    editorial_works: str = "validation/editorial-works.json"
    site_works: str = "validation/site-works.json"
    profile: str = "validation/profile.json"


@dataclass(frozen=True)
class Defaults:
    staff_roles: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "staff_roles", MappingProxyType(dict(self.staff_roles)))


@dataclass(frozen=True)
class Stage0:
    staff_ruler: bool = True
    staff_ruler_scale: float = 2.0
    staff_ruler_pad_x: int = 36
    staff_ruler_pad_y: int = 56
    system_y_tolerance: float = 0.10
    header_filter_enabled: bool = True
    header_filter_max_uly: int = 400
    header_filter_max_width: int = 900
    header_filter_min_width_ratio: float = 2.0
    strip_generic_labels: tuple[str, ...] = ("piano", "pno.", "pno")
    strip_mid_keysigs: bool = True
    strip_hairpins: bool = True
    strip_metcon_false: bool = True
    normalize_cut_time_2_2_to_4_2: bool = True
    normalize_internal_end_barlines: bool = True


@dataclass(frozen=True)
class EditionConfig:
    schema_version: int = 1
    edition: Edition = Edition()
    source: Source = Source()
    paths: Paths = Paths()
    defaults: Defaults = Defaults({"1": "organ_upper", "2": "organ_lower"})
    stage0: Stage0 = Stage0()

    def page_stem(self, page_num: int) -> str:
        return f"{self.source.scan_prefix}_{page_num:0{self.source.page_digits}d}"

    def parse_page_number(self, text: str) -> int | None:
        """Read a scan identifier embedded in a filename, URI or XML ID."""
        prefix = re.escape(self.source.scan_prefix)
        match = re.search(rf"{prefix}_(\d{{{self.source.page_digits},}})(?!\d)", text)
        if match:
            return int(match[1])
        canvas_prefix = f"{self.source.iiif_canvas_prefix.rstrip('/')}/"
        number = text.removeprefix(canvas_prefix)
        return int(number) if re.fullmatch(r"[0-9]+", number) else None

    def printed_page(self, page_num: int) -> int:
        return page_num - self.source.page_offset

    def image_number_from_printed(self, printed_page: int) -> int:
        return printed_page + self.source.page_offset

    def iiif_canvas_uri(self, page_num: int) -> str:
        return f"{self.source.iiif_canvas_prefix.rstrip('/')}/{page_num}"

    def iiif_image_uri(self, stem: str, width: int | str = "full") -> str:
        size = f"{width}," if str(width).isdigit() else width
        return f"{self.source.iiif_image_prefix.rstrip('/')}/{stem}/full/{size}/0/default{self.source.image_ext}"

    def corpus_path(self, root: Path) -> Path:
        return root / self.paths.corpus_dir

    def img_path(self, root: Path, stem: str) -> Path:
        return self.corpus_path(root) / self.paths.img_subdir / f"{stem}{self.source.image_ext}"

    def final_dir_path(self, root: Path) -> Path:
        return root / self.paths.final_dir

    def final_mei_rel(self, work_key: str) -> Path:
        return Path(self.paths.final_dir) / f"{work_key}_corr.mei"

    def zone_overrides_path(self, root: Path) -> Path:
        return root / self.paths.zone_overrides

    def alignment_overrides_path(self, root: Path) -> Path:
        return root / self.paths.alignment_overrides

    def kb_path(self, root: Path) -> Path:
        return root / self.paths.kritische_bemerkungen


def _load_table(name: str, raw: dict, default):
    if not isinstance(raw, dict):
        raise ValueError(f"{name} must be a TOML table")
    allowed = {field.name for field in fields(default)}
    if unknown := raw.keys() - allowed:
        raise ValueError(f"Unknown {name} keys: {sorted(unknown)}")
    values = {key: getattr(default, key) for key in allowed}
    for key, value in raw.items():
        expected = type(values[key])
        valid = type(value) is expected
        if expected is float:
            valid = type(value) in (float, int) and math.isfinite(value)
        elif expected is str:
            valid = isinstance(value, str) and bool(value.strip())
        elif expected is tuple:
            valid = isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)
            if valid:
                value = tuple(value)
        elif expected is MappingProxyType:
            valid = isinstance(value, dict) and all(
                re.fullmatch(r"[1-9][0-9]*", staff) and isinstance(role, str) and role.strip()
                for staff, role in value.items()
            )
        if not valid:
            raise ValueError(f"Invalid value for {name}.{key}: {value!r}")
        values[key] = value
    return type(default)(**values)


def load_edition_config(root: Path | None = None, config_path: Path | None = None) -> EditionConfig:
    """Load a versioned volume config. Missing implicit configs use Band 1 defaults."""
    root = Path(root) if root is not None else ROOT
    path = Path(config_path) if config_path is not None else root / "edition.toml"
    defaults = EditionConfig()
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        if config_path is not None:
            raise
        return defaults
    version = data.pop("schema_version", None)
    if type(version) is not int or version != 1:
        raise ValueError(f"{path}: unsupported edition schema_version {version!r}")
    allowed = {field.name for field in fields(defaults)} - {"schema_version"}
    if unknown := data.keys() - allowed:
        raise ValueError(f"{path}: unknown edition config tables: {sorted(unknown)}")
    config = EditionConfig(**{
        key: _load_table(key, data.get(key, {}), getattr(defaults, key)) for key in allowed
    })
    if config.source.scan_prefix != defaults.source.scan_prefix:
        supplied = data.get("edition", {})
        edition = config.edition
        scan = config.source.scan_prefix
        label = supplied.get("source_label", scan)
        fallbacks = {
            "id": scan,
            "display_name": f"{edition.composer} · {edition.title} ({label})",
            "source_label": label,
            "base_source_id": "src.printed",
            "base_source_urn": "",
        }
        config = replace(config, edition=replace(edition, **{
            key: value for key, value in fallbacks.items() if key not in supplied
        }))
    if not re.fullmatch(r"[A-Za-z0-9_-]+", config.source.scan_prefix):
        raise ValueError("source.scan_prefix must be a scan identifier")
    if config.source.page_digits <= 0 or not re.fullmatch(r"\.[A-Za-z0-9]+", config.source.image_ext):
        raise ValueError("source requires positive page_digits and a dotted image_ext")
    stage = config.stage0
    if stage.staff_ruler_scale <= 0 or stage.header_filter_min_width_ratio <= 0 or min(
        stage.staff_ruler_pad_x, stage.staff_ruler_pad_y, stage.system_y_tolerance,
        stage.header_filter_max_uly, stage.header_filter_max_width,
    ) < 0:
        raise ValueError("Invalid stage0 crop or system geometry settings")
    return config


def edition_root_for(path: Path, *, fallback: Path = ROOT) -> Path:
    """Find the nearest volume root for an existing input or planned output."""
    absolute = Path(path).absolute()
    for directory in (absolute, *absolute.parents):
        if (directory / "edition.toml").is_file():
            return directory
    return fallback
