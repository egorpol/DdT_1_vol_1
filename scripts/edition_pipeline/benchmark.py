"""Pure-stdlib pre-registered H1–H5 benchmark protocol, statistics, and evaluation."""
from __future__ import annotations

import json
import math
import random
import re
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

_CLEF_TOKEN_RE = re.compile(r"^[GFC][1-5]$")
POWER_LIMIT_KEYS = (
    "clean_991_separation",
    "h2_power",
    "h3_discordant_limit",
    "spot_check_upper_bound",
)

from edition_pipeline.review_status import wilson_ci

SCHEMA_VERSION = 1
PROTOCOL_ID = "ddt_vol1_h1_h5_v1"
CLEAN_991_WORKS = [
    "part1_01_wir_glaeuben_all",
    "part1_02_io_son_ferito",
    "part1_07_wehe_windgen_wehe",
    "part1_08_courante",
    "part1_09_courante",
    "part1_14_canon_01",
    "part1_14_canon_02",
    "part1_14_canon_03",
    "part1_14_canon_04",
    "part1_14_canon_05",
    "part1_14_canon_06",
    "part2_06_fantasia",
]
NON_OPUS79_PRIORITY_ITEM_IDS = [
    "part1_06_passamezzo__b1yaojbb",
    "part1_14_canon_09__c139fb98",
    "part2_11_allemande_also_gehts__wcs1gfb",
]
PLANTED_QUOTAS = {
    "pitch_step": 200,
    "accidental": 50,
    "tie": 50,
    "duration": 50,
    "missing_or_extra_note": 50,
}
REQUIRED_ARMS = ("R0", "R1", "R2", "R3", "A0", "A1", "A2", "A3", "A4")
REQUIRED_HYPOTHESES = ("H1", "H2", "H3", "H4", "H5")


class ProtocolError(ValueError):
    """Raised when a benchmark protocol fails structural validation."""


def load_benchmark_protocol(path: Path | str) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ProtocolError("Benchmark protocol must be a JSON object")
    return data


def validate_benchmark_protocol(protocol: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(protocol, dict):
        raise ProtocolError("Benchmark protocol must be a JSON object")
    if protocol.get("schema_version") != SCHEMA_VERSION:
        raise ProtocolError("schema_version must be 1")
    if protocol.get("protocol_id") != PROTOCOL_ID:
        raise ProtocolError(f"protocol_id must be {PROTOCOL_ID}")
    if protocol.get("registered_before_first_run") is not True:
        raise ProtocolError("registered_before_first_run must be true")

    clean = protocol.get("clean_991")
    if not isinstance(clean, dict):
        raise ProtocolError("clean_991 missing")
    works = clean.get("works")
    if works != CLEAN_991_WORKS:
        raise ProtocolError("clean_991.works must be the exact ordered 12-work list")
    expected = clean.get("expected") or {}
    for key, value in (("works", 12), ("pages", 30), ("systems", 188), ("bars", 991)):
        if int(expected.get(key, -1)) != value:
            raise ProtocolError(f"clean_991.expected.{key} must be {value}")
    prereq = clean.get("ground_truth_prerequisites") or {}
    if prereq.get("sswv_102_103_repaired_commit") != "7843ece":
        raise ProtocolError("sswv_102_103_repaired_commit must be 7843ece")
    unsettled = prereq.get("unsettled_cv_extra_bars")
    if not isinstance(unsettled, list) or len(unsettled) != 10:
        raise ProtocolError("unsettled_cv_extra_bars must list exactly 10 bars")
    for item in unsettled:
        if (
            not isinstance(item, list)
            or len(item) != 4
            or any(not isinstance(part, str) or not part for part in item)
        ):
            raise ProtocolError("unsettled_cv_extra_bars entries must be 4-element lists of non-empty strings")
    spot = prereq.get("blind_spot_check") or {}
    if int(spot.get("sample_size", 0)) != 120:
        raise ProtocolError("blind_spot_check.sample_size must be 120")
    if int(spot.get("max_allowed_discrepancies", -1)) != 1:
        raise ProtocolError("blind_spot_check.max_allowed_discrepancies must be 1")
    if float(spot.get("zero_diff_upper_95_bound", 0)) != 0.024655:
        raise ProtocolError("blind_spot_check.zero_diff_upper_95_bound must be 0.024655")
    inventory = clean.get("c_clef_inventory") or {}
    if int(inventory.get("any_staff_bars", -1)) != 190:
        raise ProtocolError("clean_991.c_clef_inventory.any_staff_bars must be 190")
    if int(inventory.get("mutable_note_bars", -1)) != 189:
        raise ProtocolError("clean_991.c_clef_inventory.mutable_note_bars must be 189")
    if inventory.get("rests_only_measure_id") != "o1vt7mw7":
        raise ProtocolError("clean_991.c_clef_inventory.rests_only_measure_id must be o1vt7mw7")

    known = protocol.get("known_79")
    if not isinstance(known, dict):
        raise ProtocolError("known_79 missing")
    if known.get("uncorrected_git_rev") != "41cea34":
        raise ProtocolError("known_79.uncorrected_git_rev must be 41cea34")
    for key, value in (
        ("expected_error_bars", 79),
        ("expected_control_bars", 158),
        ("expected_total_bars", 237),
        ("expected_works", 28),
        ("expected_pages", 47),
    ):
        if int(known.get(key, -1)) != value:
            raise ProtocolError(f"known_79.{key} must be {value}")
    if known.get("non_opus79_priority_item_ids") != NON_OPUS79_PRIORITY_ITEM_IDS:
        raise ProtocolError("known_79.non_opus79_priority_item_ids mismatch")
    matching = known.get("control_matching") or {}
    if int(matching.get("controls_per_error_bar", 0)) != 2:
        raise ProtocolError("controls_per_error_bar must be 2")
    if matching.get("match_feature") != "note_count_density":
        raise ProtocolError("match_feature must be note_count_density")
    if matching.get("same_page_preferred") is not True:
        raise ProtocolError("known_79.control_matching.same_page_preferred must be true")
    error_bars = known.get("error_bars")
    if not isinstance(error_bars, list) or len(error_bars) != 79:
        raise ProtocolError("known_79.error_bars must contain exactly 79 entries")
    seen_ids: set[str] = set()
    for row in error_bars:
        if not isinstance(row, dict):
            raise ProtocolError("known_79 error bar must be an object")
        for field in (
            "item_id", "work_key", "bsb_stem", "printed_page", "measure_id",
            "measure_n", "c_clef_any_staff", "active_clefs",
        ):
            if field not in row:
                raise ProtocolError(f"known_79 error bar missing {field}")
        if row["item_id"] in seen_ids:
            raise ProtocolError(f"duplicate known_79 item_id {row['item_id']}")
        seen_ids.add(row["item_id"])
        if row["item_id"] in NON_OPUS79_PRIORITY_ITEM_IDS:
            raise ProtocolError("non-opus79 priority item leaked into error_bars")
        clefs = row.get("active_clefs")
        if (
            not isinstance(clefs, list)
            or not clefs
            or any(not isinstance(token, str) or not _CLEF_TOKEN_RE.match(token) for token in clefs)
        ):
            raise ProtocolError(f"known_79 error bar {row['item_id']} active_clefs must be a non-empty list of clef tokens")

    planted = protocol.get("planted_400")
    if not isinstance(planted, dict):
        raise ProtocolError("planted_400 missing")
    if planted.get("source_set") != "clean_991":
        raise ProtocolError("planted_400.source_set must be clean_991")
    if int(planted.get("seed", 0)) != 20261226:
        raise ProtocolError("planted_400.seed must be 20261226")
    if int(planted.get("total_bars", 0)) != 400:
        raise ProtocolError("planted_400.total_bars must be 400")
    if planted.get("one_change_per_bar") is not True:
        raise ProtocolError("planted_400.one_change_per_bar must be true")
    if int(planted.get("min_c_clef_bars", 0)) != 100:
        raise ProtocolError("planted_400.min_c_clef_bars must be 100")
    quotas = planted.get("quotas") or {}
    if quotas != PLANTED_QUOTAS:
        raise ProtocolError("planted_400.quotas mismatch")
    if sum(int(v) for v in quotas.values()) != 400:
        raise ProtocolError("planted_400 quotas must sum to 400")

    arms = protocol.get("arms")
    if not isinstance(arms, dict):
        raise ProtocolError("arms missing")
    expected_arms = {
        "A0": ("audit", "Anchored Stage 3a packet (legacy Stage-2-aware findings audit)."),
        "A1": ("audit", "Blind Stage 3a transcription compared against Stage 2."),
        "A2": ("audit", "Second-vendor blind Stage 3a transcription."),
        "A3": ("audit", "Deterministic CV notehead_geometry position check, zero LLM cost."),
        "A4": ("audit", "Blind Stage 3a plus deterministic position-check flags."),
        "R0": ("reading", "Current Stage 2 reading model on the registered dataset."),
        "R1": ("reading", "Cheaper Stage 2 reading model (token-cost alternative to R0)."),
        "R2": ("reading", "External-vendor Stage 2 reading via isolated blind vision adapter."),
        "R3": ("reading", "Stage 2 reading with neutral staff-ruler facsimile crops (H4)."),
    }
    for arm_id in REQUIRED_ARMS:
        spec = arms.get(arm_id)
        if not isinstance(spec, dict):
            raise ProtocolError(f"missing arm {arm_id}")
        kind, description = expected_arms[arm_id]
        if spec.get("kind") != kind or spec.get("description") != description:
            raise ProtocolError(f"arm {arm_id} kind/description mismatch")
        if set(spec) - {"kind", "description"}:
            raise ProtocolError(f"arm {arm_id} has unexpected fields")
    pilot = protocol.get("pilot_policy") or {}
    if pilot.get("one_page_first") is not True:
        raise ProtocolError("pilot_policy.one_page_first must be true")

    hyps = protocol.get("hypotheses")
    if not isinstance(hyps, dict):
        raise ProtocolError("hypotheses missing")
    expected_hyps = {
        "H1": {
            "accept_if": "A1.recall - A0.recall >= 0.15",
            "comparison": "A1 vs A0",
            "dataset": "planted_400",
            "fallback": "keep anchored Stage 3a packet",
            "min_delta_recall": 0.15,
        },
        "H2": {
            "accept_if": "A2.recall - A1.recall >= 0.20",
            "comparison": "A2 vs A1",
            "dataset": "known_79",
            "fallback": "do not pay for a second vendor on music",
            "min_delta_recall": 0.20,
        },
        "H3": {
            "accept_if": "(R1.wrong_bars - R0.wrong_bars) < 10 AND R1.total_tokens <= 0.50 * R0.total_tokens (including child agents)",
            "comparison": "R1 vs R0",
            "dataset": "clean_991",
            "fallback": "keep current model for reading",
            "max_wrong_bars_delta": 10,
            "max_token_ratio": 0.5,
        },
        "H4": {
            "accept_if": "R3.wrong_bars <= 0.50 * R0.wrong_bars",
            "comparison": "R3 vs R0",
            "dataset": "known_79",
            "fallback": "drop the staff ruler",
            "power_caveat": "if R0.error_rate < 0.40",
            "max_wrong_ratio": 0.5,
        },
        "H5": {
            "accept_if": "recall >= 0.65 on planted pitch errors AND flag_rate <= 0.035",
            "comparison": "A3 position check",
            "dataset": "first_20_pages_band_2",
            "fallback": "re-tune position check before using it as a gate",
            "min_recall": 0.65,
            "max_flag_rate": 0.035,
        },
    }
    for hid, expected in expected_hyps.items():
        spec = hyps.get(hid)
        if not isinstance(spec, dict):
            raise ProtocolError(f"{hid} missing")
        for key, value in expected.items():
            if spec.get(key) != value:
                raise ProtocolError(f"{hid}.{key} mismatch")
        extra = set(spec) - set(expected)
        if extra:
            raise ProtocolError(f"{hid} has unexpected fields: {sorted(extra)}")

    power = protocol.get("power_limits")
    if not isinstance(power, dict) or not power:
        raise ProtocolError("power_limits must be a non-empty dict")
    for key in POWER_LIMIT_KEYS:
        value = power.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ProtocolError(f"power_limits.{key} must be a non-empty string")
    return {"ok": True, "protocol_id": PROTOCOL_ID, "hypotheses": list(REQUIRED_HYPOTHESES)}


def mcnemar_exact(b: int, c: int) -> dict[str, Any]:
    b = int(b)
    c = int(c)
    n = b + c
    if n == 0:
        p_value = 1.0
        chi2_cc = 0.0
    else:
        tail = sum(math.comb(n, k) for k in range(min(b, c) + 1))
        p_value = min(1.0, 2.0 * tail / (2 ** n))
        chi2_cc = (max(0.0, abs(b - c) - 1.0) ** 2) / n
    return {"p_value": p_value, "chi2_cc": chi2_cc, "b": b, "c": c, "discordant": n}


def _binom_cdf(k: int, n: int, p: float) -> float:
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 1.0 if k >= n else 0.0
    total = 0.0
    for i in range(k + 1):
        total += math.comb(n, i) * (p ** i) * ((1.0 - p) ** (n - i))
    return min(1.0, total)


def clopper_pearson_upper(k: int, n: int, *, alpha: float = 0.05) -> float:
    k = int(k)
    n = int(n)
    if n <= 0 or k >= n:
        return 1.0
    if k < 0:
        k = 0
    if k == 0:
        return 1.0 - (alpha ** (1.0 / n))
    lo = 0.0
    hi = 1.0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        # Upper bound solves P(X <= k | p) = alpha
        if _binom_cdf(k, n, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return hi


def page_clustered_bootstrap_ci(
    records: list[dict[str, Any]],
    metric_fn: Callable[[list[dict[str, Any]]], float | None],
    *,
    page_key: str = "page_key",
    n_resamples: int = 2000,
    alpha: float = 0.05,
    seed: int = 20261226,
) -> dict[str, Any]:
    pages: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for rec in records:
        key = str(rec.get(page_key) or rec.get("bsb_stem") or rec.get("page") or "")
        if key not in pages:
            pages[key] = []
            order.append(key)
        pages[key].append(rec)
    estimate = metric_fn(records) if records else None
    if estimate is not None:
        try:
            fest = float(estimate)
        except (TypeError, ValueError):
            estimate = None
        else:
            if math.isnan(fest) or math.isinf(fest):
                estimate = None
            else:
                estimate = fest
    values: list[float] = []
    rng = random.Random(seed)
    n_pages = len(order)
    if n_pages == 0:
        return {
            "estimate": estimate,
            "ci_low": None,
            "ci_high": None,
            "n_pages": 0,
            "n_resamples": n_resamples,
            "valid_resamples": 0,
            "alpha": alpha,
        }
    for _ in range(int(n_resamples)):
        sample: list[dict[str, Any]] = []
        for _j in range(n_pages):
            chosen = order[rng.randrange(n_pages)]
            sample.extend(pages[chosen])
        value = metric_fn(sample)
        if value is None:
            continue
        try:
            fval = float(value)
        except (TypeError, ValueError):
            continue
        if math.isnan(fval) or math.isinf(fval):
            continue
        values.append(fval)
    values.sort()
    if not values:
        return {
            "estimate": estimate,
            "ci_low": None,
            "ci_high": None,
            "n_pages": n_pages,
            "n_resamples": n_resamples,
            "valid_resamples": 0,
            "alpha": alpha,
        }
    lo_idx = int(math.floor((alpha / 2.0) * (len(values) - 1)))
    hi_idx = int(math.ceil((1.0 - alpha / 2.0) * (len(values) - 1)))
    lo_idx = max(0, min(lo_idx, len(values) - 1))
    hi_idx = max(0, min(hi_idx, len(values) - 1))
    return {
        "estimate": estimate,
        "ci_low": values[lo_idx],
        "ci_high": values[hi_idx],
        "n_pages": n_pages,
        "n_resamples": n_resamples,
        "valid_resamples": len(values),
        "alpha": alpha,
    }


def _canonical_staff_dsl(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return None


def score_spotcheck_responses(
    key: dict[str, Any],
    responses: dict[str, Any],
    *,
    max_allowed_discrepancies: int = 1,
    required_sample_size: int | None = None,
) -> dict[str, Any]:
    expected = key.get("bars") or key.get("items") or []
    if isinstance(expected, dict):
        expected_items = list(expected.values())
    else:
        expected_items = list(expected)
    expected_count = int(key.get("expected_count") or key.get("sample_size") or len(expected_items))
    resp_map: dict[str, Any] = {}
    duplicate_ids: list[str] = []
    invalid_responses = 0
    if isinstance(responses, list):
        for item in responses:
            if not isinstance(item, dict):
                invalid_responses += 1
                continue
            bar_id = str(item.get("bar_id") or item.get("id") or "")
            if not bar_id:
                invalid_responses += 1
                continue
            if bar_id in resp_map:
                duplicate_ids.append(bar_id)
            resp_map[bar_id] = item
    elif isinstance(responses, dict):
        if isinstance(responses.get("responses"), (dict, list)):
            raw = responses["responses"]
        elif isinstance(responses.get("decisions"), dict):
            raw = responses["decisions"]
        else:
            raw = responses
        if isinstance(raw, list):
            return score_spotcheck_responses(
                key, raw,
                max_allowed_discrepancies=max_allowed_discrepancies,
                required_sample_size=required_sample_size,
            )
        if isinstance(raw, dict):
            resp_map = dict(raw)
        else:
            invalid_responses += 1
    else:
        invalid_responses += 1
    expected_ids = [str(item.get("bar_id") or item.get("id") or "") for item in expected_items]
    extra_ids = [bar_id for bar_id in resp_map if bar_id not in set(expected_ids)]
    missing_responses = 0
    discrepancies = 0
    c_clef_discrepancies = 0
    total = 0
    details = []
    for item in expected_items:
        bar_id = str(item.get("bar_id") or item.get("id") or "")
        total += 1
        given = resp_map.get(bar_id)
        truth = item.get("is_correct")
        if truth is None:
            truth = item.get("expected_correct", True)
        given_correct = None
        mismatch = True
        if given is None:
            missing_responses += 1
        elif isinstance(given, dict) and "staff_dsl" in given:
            canonical = _canonical_staff_dsl(item.get("canonical_staff_dsl") or item.get("canonical_reading"))
            given_dsl = _canonical_staff_dsl(given.get("staff_dsl"))
            if canonical is None or given_dsl is None:
                invalid_responses += 1
            else:
                given_correct = given_dsl == canonical
                mismatch = not given_correct
        elif isinstance(given, dict):
            for field in ("is_correct", "matches_print", "matches_encoding"):
                if field in given:
                    given_correct = given.get(field)
                    break
            if type(given_correct) is not bool:
                invalid_responses += 1
                given_correct = None
            mismatch = given_correct is None or given_correct != bool(truth) if type(truth) is bool else True
            if type(truth) is not bool:
                invalid_responses += 1
                mismatch = True
        elif type(given) is bool:
            given_correct = given
            mismatch = given_correct != bool(truth) if type(truth) is bool else True
            if type(truth) is not bool:
                invalid_responses += 1
                mismatch = True
        else:
            invalid_responses += 1
        if mismatch:
            discrepancies += 1
            if item.get("clef_group") == "c_clef" or item.get("c_clef_any_staff"):
                c_clef_discrepancies += 1
        details.append({"bar_id": bar_id, "discrepancy": mismatch})
    upper = clopper_pearson_upper(discrepancies, total if total else expected_count)
    sample_ok = True
    if required_sample_size is not None and total != int(required_sample_size):
        sample_ok = False
    passed = (
        expected_count >= 1
        and len(expected_items) == expected_count
        and total == expected_count
        and sample_ok
        and len(resp_map) == expected_count
        and not duplicate_ids
        and not extra_ids
        and missing_responses == 0
        and invalid_responses == 0
        and discrepancies <= int(max_allowed_discrepancies)
    )
    return {
        "total": total,
        "expected_count": expected_count,
        "sample_size": int(key.get("sample_size") or expected_count),
        "clean991_inventory_sha256": key.get("clean991_inventory_sha256"),
        "discrepancies": discrepancies,
        "c_clef_discrepancies": c_clef_discrepancies,
        "clopper_pearson_upper_95": upper,
        "max_allowed_discrepancies": int(max_allowed_discrepancies),
        "missing_responses": missing_responses,
        "invalid_responses": invalid_responses,
        "duplicate_bar_ids": duplicate_ids,
        "passed": passed,
        "bound_note": "Nominal Clopper-Pearson upper bound under stratified sampling",
        "details": details,
    }


def _bar_id(row: dict[str, Any]) -> str:
    if row.get("bar_id"):
        return str(row["bar_id"])
    work = row.get("work_key") or ""
    mid = row.get("measure_id") or ""
    return f"{work}::{mid}" if work else str(mid)


def _clef_stratum(row: dict[str, Any]) -> str:
    if row.get("clef_group") in {"c_clef", "g_f_clef"}:
        return str(row["clef_group"])
    if row.get("c_clef_any_staff") is True:
        return "c_clef"
    return "g_f_clef"


def _token_total(value: Any) -> int:
    if isinstance(value, dict):
        if value.get("total_tokens") is not None:
            return int(value.get("total_tokens") or 0)
        return int(value.get("input_tokens") or 0) + int(value.get("cache_read_tokens") or 0) + int(value.get("output_tokens") or 0)
    if value is None:
        return 0
    return int(value)


def _tokens_from(telemetry: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(telemetry, dict):
        return {"effective_tokens": 0, "fresh_tokens": 0, "resumed_tokens": 0}
    if "effective_tokens" in telemetry or "effective_total_tokens" in telemetry:
        effective = _token_total(telemetry.get("effective_tokens") if "effective_tokens" in telemetry else telemetry.get("effective_total_tokens"))
        if telemetry.get("effective_total_tokens") is not None and not isinstance(telemetry.get("effective_tokens"), dict):
            effective = int(telemetry.get("effective_total_tokens") or effective)
        fresh = telemetry.get("fresh_tokens")
        resumed = telemetry.get("resumed_tokens")
        if fresh is None and resumed is None:
            fresh_n, resumed_n = effective, 0
        else:
            fresh_n = _token_total(fresh) if fresh is not None else 0
            resumed_n = _token_total(resumed) if resumed is not None else 0
        return {
            "effective_tokens": effective,
            "fresh_tokens": fresh_n,
            "resumed_tokens": resumed_n,
            "tokens_recorded": telemetry.get("tokens_recorded", telemetry.get("all_tokens_recorded")),
            "unrecorded_calls": int(telemetry.get("unrecorded_calls") or 0),
        }
    tokens = telemetry.get("tokens") if isinstance(telemetry.get("tokens"), dict) else telemetry
    total = _token_total(tokens.get("total_tokens") if isinstance(tokens, dict) else tokens)
    if total == 0 and isinstance(tokens, dict):
        total = _token_total(tokens.get("effective_tokens"))
    recorded = None
    unrecorded = 0
    if isinstance(tokens, dict):
        recorded = tokens.get("tokens_recorded")
        unrecorded = int(tokens.get("unrecorded_calls") or 0)
    return {
        "effective_tokens": total,
        "fresh_tokens": total,
        "resumed_tokens": 0,
        "tokens_recorded": recorded,
        "unrecorded_calls": unrecorded,
    }


def _recall(tp: int, fn: int) -> float | None:
    den = tp + fn
    return (tp / den) if den else None


def _rate(num: int, den: int, scale: float = 1.0) -> float | None:
    return ((num / den) * scale) if den else None


def _audit_counts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    tp = fn = fp = tn = 0
    proposed = 0
    wrong_edits = 0
    for row in rows:
        truth_error = bool(row.get("is_error"))
        pred_error = bool(row.get("predicted_error"))
        if row.get("proposed_edit"):
            proposed += 1
            if row.get("wrong_edit"):
                wrong_edits += 1
        if truth_error and pred_error:
            tp += 1
        elif truth_error and not pred_error:
            fn += 1
        elif (not truth_error) and pred_error:
            fp += 1
        else:
            tn += 1
    correct = tn + fp
    recall = _recall(tp, fn)
    fa = _rate(fp, correct, 100.0)
    we = _rate(wrong_edits, proposed, 100.0)
    return {
        "tp": tp, "fn": fn, "fp": fp, "tn": tn,
        "proposed_edits": proposed, "wrong_edits": wrong_edits,
        "recall": recall,
        "false_alarms_per_100_correct": fa,
        "wrong_edits_per_100_proposed": we,
        "n": len(rows),
    }


def _reading_counts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    wrong = sum(1 for row in rows if row.get("wrong"))
    total = len(rows)
    proposed = sum(1 for row in rows if row.get("proposed_edit"))
    wrong_edits = sum(1 for row in rows if row.get("wrong_edit"))
    return {
        "wrong_bars": wrong,
        "total_bars": total,
        "bar_error_rate": (wrong / total) if total else None,
        "wrong_edits_per_100_proposed": _rate(wrong_edits, proposed, 100.0),
        "proposed_edits": proposed,
        "wrong_edits": wrong_edits,
    }


def _scale_ci(pair: tuple[float, float] | list[float], scale: float = 100.0) -> list[float]:
    return [float(pair[0]) * scale, float(pair[1]) * scale]


def _attach_audit_cis(counts: dict[str, Any], rows: list[dict[str, Any]], seed: int) -> dict[str, Any]:
    recall_ci = wilson_ci(counts["tp"], counts["tp"] + counts["fn"])
    we_ci = wilson_ci(counts["wrong_edits"], counts["proposed_edits"]) if counts["proposed_edits"] else (0.0, 0.0)

    def recall_metric(sample: list[dict[str, Any]]) -> float | None:
        return _audit_counts(sample)["recall"]

    def fa_metric(sample: list[dict[str, Any]]) -> float | None:
        return _audit_counts(sample)["false_alarms_per_100_correct"]

    def we_metric(sample: list[dict[str, Any]]) -> float | None:
        return _audit_counts(sample)["wrong_edits_per_100_proposed"]

    out = dict(counts)
    out["recall_wilson_ci"] = list(recall_ci)
    out["recall_bootstrap_ci"] = page_clustered_bootstrap_ci(rows, recall_metric, seed=seed)
    out["false_alarms_bootstrap_ci"] = page_clustered_bootstrap_ci(rows, fa_metric, seed=seed)
    out["wrong_edits_wilson_ci"] = _scale_ci(we_ci)
    out["wrong_edits_bootstrap_ci"] = page_clustered_bootstrap_ci(rows, we_metric, seed=seed)
    return out


def _attach_reading_cis(counts: dict[str, Any], rows: list[dict[str, Any]], seed: int) -> dict[str, Any]:
    err_ci = wilson_ci(counts["wrong_bars"], counts["total_bars"])

    def err_metric(sample: list[dict[str, Any]]) -> float | None:
        return _reading_counts(sample)["bar_error_rate"]

    out = dict(counts)
    out["bar_error_rate_wilson_ci"] = list(err_ci)
    out["bar_error_rate_bootstrap_ci"] = page_clustered_bootstrap_ci(rows, err_metric, seed=seed)
    we_ci = wilson_ci(counts["wrong_edits"], counts["proposed_edits"]) if counts["proposed_edits"] else (0.0, 0.0)
    out["wrong_edits_wilson_ci"] = _scale_ci(we_ci)
    return out


def _reading_wrong(pred: dict[str, Any]) -> tuple[bool, bool]:
    """Return (wrong, missing). Missing predictions count as wrong."""
    if not pred:
        return True, True
    if "bar_correct" in pred:
        val = pred.get("bar_correct")
        return (not bool(val), False) if type(val) is bool else (True, False)
    if "correct" in pred:
        val = pred.get("correct")
        return (not bool(val), False) if type(val) is bool else (True, False)
    if "wrong" in pred:
        return bool(pred.get("wrong")), False
    if "predicted_wrong" in pred:
        return bool(pred.get("predicted_wrong")), False
    if "mismatch" in pred:
        return bool(pred.get("mismatch")), False
    return True, True


def score_arm_predictions(
    ground_truth_bars: list[dict[str, Any]],
    predictions_by_bar: dict[str, dict[str, Any]],
    *,
    arm_id: str,
    arm_kind: str,
    telemetry: dict[str, Any] | None = None,
    seed: int = 20261226,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    missing_predictions = 0
    kind = "audit" if (arm_kind.startswith("audit") or arm_id.startswith("A")) else "reading"
    for truth in ground_truth_bars:
        bid = _bar_id(truth)
        pred = predictions_by_bar.get(bid) or predictions_by_bar.get(str(truth.get("measure_id") or "")) or {}
        work_surface_key = str(
            truth.get("work_surface_key")
            or truth.get("page_key")
            or f"{truth.get('work_key') or ''}:{truth.get('bsb_stem') or ''}"
        )
        page_cluster_key = str(truth.get("page_cluster_key") or truth.get("bsb_stem") or work_surface_key)
        row = {
            **truth,
            "bar_id": bid,
            "page_key": page_cluster_key,
            "page_cluster_key": page_cluster_key,
            "work_surface_key": work_surface_key,
            "clef_group": _clef_stratum(truth),
            "is_error": bool(truth.get("is_error") or truth.get("error") or truth.get("planted")),
            "predicted_error": bool(pred.get("predicted_error") or pred.get("flagged") or pred.get("error")),
            "proposed_edit": bool(pred.get("proposed_edit")),
            "wrong_edit": bool(pred.get("wrong_edit")),
            "error_type": truth.get("error_type") or truth.get("category"),
        }
        if kind == "reading":
            wrong, missing = _reading_wrong(pred if pred else {})
            row["wrong"] = wrong
            if missing:
                missing_predictions += 1
        elif not pred:
            missing_predictions += 1
            row["predicted_error"] = False
        rows.append(row)

    tokens = _tokens_from(telemetry)
    pages = {row["page_cluster_key"] for row in rows}
    work_pages = {row["work_surface_key"] for row in rows}
    minutes = None
    if telemetry and telemetry.get("workflow_wall_seconds") is not None and pages:
        minutes = (float(telemetry["workflow_wall_seconds"]) / 60.0) / max(1, len(pages))
    elif telemetry and telemetry.get("minutes_per_page") is not None:
        minutes = float(telemetry["minutes_per_page"])

    def subset(pred) -> list[dict[str, Any]]:
        return [row for row in rows if pred(row)]

    bar_outcomes: dict[str, bool] = {}
    bar_clefs: dict[str, str] = {row["bar_id"]: str(row["clef_group"]) for row in rows}
    bar_is_error: dict[str, bool] = {row["bar_id"]: bool(row["is_error"]) for row in rows}
    if kind == "audit":
        overall = _attach_audit_cis(_audit_counts(rows), rows, seed)
        for row in rows:
            bar_outcomes[row["bar_id"]] = bool(row["is_error"]) == bool(row["predicted_error"])
        by_clef = {
            "c_clef": _attach_audit_cis(_audit_counts(subset(lambda r: r["clef_group"] == "c_clef")), subset(lambda r: r["clef_group"] == "c_clef"), seed),
            "g_f_clef": _attach_audit_cis(_audit_counts(subset(lambda r: r["clef_group"] != "c_clef")), subset(lambda r: r["clef_group"] != "c_clef"), seed),
        }
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(str(row.get("error_type") or "unspecified"), []).append(row)
        by_error_type = {k: _attach_audit_cis(_audit_counts(v), v, seed) for k, v in grouped.items()}
        metrics = dict(overall)
    else:
        overall = _attach_reading_cis(_reading_counts(rows), rows, seed)
        for row in rows:
            bar_outcomes[row["bar_id"]] = not bool(row["wrong"])
        by_clef = {
            "c_clef": _attach_reading_cis(_reading_counts(subset(lambda r: r["clef_group"] == "c_clef")), subset(lambda r: r["clef_group"] == "c_clef"), seed),
            "g_f_clef": _attach_reading_cis(_reading_counts(subset(lambda r: r["clef_group"] != "c_clef")), subset(lambda r: r["clef_group"] != "c_clef"), seed),
        }
        grouped = {}
        for row in rows:
            grouped.setdefault(str(row.get("error_type") or "unspecified"), []).append(row)
        by_error_type = {k: _attach_reading_cis(_reading_counts(v), v, seed) for k, v in grouped.items()}
        metrics = dict(overall)
    metrics["missing_predictions"] = missing_predictions

    return {
        "arm_id": arm_id,
        "arm_kind": kind,
        "metrics": metrics,
        "by_clef_stratum": by_clef,
        "by_error_type": by_error_type,
        "tokens": tokens,
        "total_tokens": tokens["effective_tokens"],
        "tokens_recorded": tokens.get("tokens_recorded"),
        "unrecorded_calls": int(tokens.get("unrecorded_calls") or 0),
        "minutes_per_page": minutes,
        "pages_evaluated": len(pages),
        "work_pages_evaluated": len(work_pages),
        "bar_outcomes": bar_outcomes,
        "bar_clefs": bar_clefs,
        "bar_is_error": bar_is_error,
        "n_bars": len(rows),
        "missing_predictions": missing_predictions,
    }


def _arm_metric(arm: dict[str, Any] | None, *keys: str) -> Any:
    if not isinstance(arm, dict):
        return None
    cur: Any = arm
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            if key in arm:
                cur = arm[key]
            elif isinstance(arm.get("metrics"), dict) and key in arm["metrics"]:
                cur = arm["metrics"][key]
            else:
                return None
        else:
            cur = cur[key]
    return cur


def _paired_mcnemar(
    a: dict[str, Any] | None,
    b: dict[str, Any] | None,
    *,
    clef: str | None = None,
    error_bars: bool | None = None,
) -> dict[str, Any] | None:
    if not isinstance(a, dict) or not isinstance(b, dict):
        return None
    ao = a.get("bar_outcomes") or {}
    bo = b.get("bar_outcomes") or {}
    if not ao or not bo:
        return None
    keys = [k for k in ao if k in bo]
    if clef is not None:
        clefs_a = a.get("bar_clefs") if isinstance(a.get("bar_clefs"), dict) else {}
        clefs_b = b.get("bar_clefs") if isinstance(b.get("bar_clefs"), dict) else {}
        tagged = [k for k in ao if k.endswith("|c_clef") or k.endswith("|g_f_clef")]
        if clefs_a or clefs_b:
            keys = [
                k for k in keys
                if (clefs_a.get(k) or clefs_b.get(k)) == clef
            ]
        elif tagged:
            suffix = "|c_clef" if clef == "c_clef" else "|g_f_clef"
            keys = [k for k in ao if k in bo and k.endswith(suffix)]
        else:
            return None
    if error_bars is not None:
        flags_a = a.get("bar_is_error") if isinstance(a.get("bar_is_error"), dict) else {}
        flags_b = b.get("bar_is_error") if isinstance(b.get("bar_is_error"), dict) else {}
        keys = [k for k in keys if bool(flags_a.get(k, flags_b.get(k))) is bool(error_bars)]
    b_count = c_count = 0
    for key in keys:
        a_ok = bool(ao[key])
        b_ok = bool(bo[key])
        if a_ok and not b_ok:
            b_count += 1
        elif (not a_ok) and b_ok:
            c_count += 1
    return mcnemar_exact(b_count, c_count)


def _arm_ready(arm: dict[str, Any] | None) -> str | None:
    if not isinstance(arm, dict):
        return "missing arm result"
    n_bars = arm.get("n_bars")
    if n_bars is None:
        n_bars = _arm_metric(arm, "n") or _arm_metric(arm, "total_bars")
    if n_bars is not None and int(n_bars) == 0:
        return "n_bars == 0"
    pages = arm.get("pages_evaluated")
    if pages is not None and int(pages) == 0:
        return "pages_evaluated == 0"
    return None


def _resolve_arm(arm_results: dict[str, Any], arm_id: str, dataset: str | None) -> dict[str, Any] | None:
    """Look up an arm result, preferring dataset-qualified keys when hypotheses share arm IDs."""
    if not isinstance(arm_results, dict):
        return None
    candidates = []
    if dataset:
        candidates.extend([
            f"{arm_id}@{dataset}",
            f"{arm_id}:{dataset}",
        ])
        nested = arm_results.get(arm_id)
        if isinstance(nested, dict) and dataset in nested and "metrics" not in nested and "bar_outcomes" not in nested:
            value = nested.get(dataset)
            if isinstance(value, dict):
                if value.get("dataset") not in (None, dataset):
                    return None
                return value
    candidates.append(arm_id)
    for key in candidates:
        value = arm_results.get(key)
        if isinstance(value, dict) and ("metrics" in value or "bar_outcomes" in value or "wrong_bars" in value or "recall" in value):
            recorded = value.get("dataset")
            if dataset:
                if key == arm_id and recorded != dataset:
                    continue
                if recorded not in (None, dataset) and key != arm_id:
                    continue
                if key == arm_id and recorded is None:
                    continue
            return value
    return None


def _count_pair(arm: dict[str, Any], tp_key: str = "tp", den_keys: tuple[str, str] = ("tp", "fn")) -> tuple[int | None, int | None]:
    tp = _arm_metric(arm, tp_key)
    fn = _arm_metric(arm, den_keys[1]) if den_keys[1] != tp_key else None
    if tp is None:
        return None, None
    if den_keys[1] == "fn":
        if fn is None:
            return int(tp), None
        return int(tp), int(tp) + int(fn)
    return int(tp), None


def _fraction_from_arm_recall(arm: dict[str, Any]) -> Fraction | None:
    tp = _arm_metric(arm, "tp")
    fn = _arm_metric(arm, "fn")
    if tp is not None and fn is not None and (int(tp) + int(fn)) > 0:
        return Fraction(int(tp), int(tp) + int(fn))
    recall = _arm_metric(arm, "recall")
    if recall is None:
        return None
    return Fraction(str(recall))


def _clef_breakdown(arm: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(arm, dict):
        return None
    strata = arm.get("by_clef_stratum")
    return strata if isinstance(strata, dict) else None


def _n_bars(arm: dict[str, Any]) -> int | None:
    n_bars = arm.get("n_bars")
    if n_bars is None:
        n_bars = _arm_metric(arm, "n") or _arm_metric(arm, "total_bars")
    return int(n_bars) if n_bars is not None else None


def _audit_error_clean(arm: dict[str, Any]) -> tuple[int | None, int | None]:
    tp = _arm_metric(arm, "tp")
    fn = _arm_metric(arm, "fn")
    tn = _arm_metric(arm, "tn")
    fp = _arm_metric(arm, "fp")
    errors = int(tp) + int(fn) if tp is not None and fn is not None else None
    clean = int(tn) + int(fp) if tn is not None and fp is not None else None
    return errors, clean


def _cohort_ok(hid: str, left: dict[str, Any], right: dict[str, Any] | None = None) -> bool:
    n = _n_bars(left)
    if hid == "H1":
        errors, clean = _audit_error_clean(left)
        return n == 991 and errors == 400 and clean == 591
    if hid == "H2":
        errors, clean = _audit_error_clean(left)
        return n == 237 and errors == 79 and clean == 158
    if hid == "H3":
        total = _arm_metric(left, "total_bars") or n
        return int(total or 0) == 991
    if hid == "H4":
        total = int(_arm_metric(left, "total_bars") or n or 0)
        flags = left.get("bar_is_error") if isinstance(left.get("bar_is_error"), dict) else {}
        error_n = sum(1 for value in flags.values() if value)
        if total == 79:
            return True
        return total == 237 and error_n == 79
    return True


def _paired_keys_match(left: dict[str, Any], right: dict[str, Any]) -> bool:
    ao = left.get("bar_outcomes") if isinstance(left.get("bar_outcomes"), dict) else {}
    bo = right.get("bar_outcomes") if isinstance(right.get("bar_outcomes"), dict) else {}
    if not ao or not bo:
        return True
    return set(ao) == set(bo)


def _h3_tokens_complete(arm: dict[str, Any]) -> bool:
    tokens = arm.get("total_tokens")
    if tokens is None:
        tokens = _token_total((arm.get("tokens") or {}).get("effective_tokens"))
    recorded = arm.get("tokens_recorded")
    if recorded is None and isinstance(arm.get("tokens"), dict):
        recorded = arm["tokens"].get("tokens_recorded")
        if recorded is None:
            recorded = arm["tokens"].get("all_tokens_recorded")
    unrecorded = arm.get("unrecorded_calls")
    if unrecorded is None and isinstance(arm.get("tokens"), dict):
        unrecorded = arm["tokens"].get("unrecorded_calls")
    if int(tokens or 0) <= 0:
        return False
    if recorded is False:
        return False
    if unrecorded is not None and int(unrecorded) != 0:
        return False
    return True


def _flatten_arm_results(arm_results: dict[str, Any]) -> dict[str, Any]:
    flat: dict[str, Any] = {}
    if not isinstance(arm_results, dict):
        return flat
    for key, val in arm_results.items():
        if (
            isinstance(val, dict)
            and "metrics" not in val
            and "bar_outcomes" not in val
            and "wrong_bars" not in val
            and "recall" not in val
            and any(isinstance(inner, dict) for inner in val.values())
        ):
            for dataset, inner in val.items():
                if isinstance(inner, dict):
                    rec = dict(inner)
                    rec.setdefault("dataset", dataset)
                    rec.setdefault("arm_id", key)
                    flat[f"{key}@{dataset}"] = rec
            continue
        if isinstance(val, dict):
            flat[key] = val
    return flat


def evaluate_hypotheses(
    protocol: dict[str, Any],
    arm_results: dict[str, dict[str, Any]],
    *,
    h5_result: dict[str, Any] | None = None,
    allow_partial_cohort: bool = False,
) -> dict[str, Any]:
    validate_benchmark_protocol(protocol)
    hyps = protocol["hypotheses"]
    decisions: dict[str, Any] = {}
    arm_results = _flatten_arm_results(arm_results)

    def pending(hid: str, reason: str, preview: dict[str, Any] | None = None) -> dict[str, Any]:
        spec = hyps[hid]
        payload = {
            "status": "pending",
            "reason": reason,
            "fallback": spec.get("fallback"),
            "accept_if": spec.get("accept_if"),
        }
        if preview is not None:
            payload["pilot_preview"] = preview
        return payload

    def mcnemar_block(left, right) -> dict[str, Any]:
        return {
            "mcnemar": _paired_mcnemar(left, right),
            "mcnemar_error_bars": _paired_mcnemar(left, right, error_bars=True),
            "mcnemar_control_bars": _paired_mcnemar(left, right, error_bars=False),
            "mcnemar_c_clef": _paired_mcnemar(left, right, clef="c_clef"),
            "mcnemar_g_f_clef": _paired_mcnemar(left, right, clef="g_f_clef"),
            "mcnemar_error_bars_c_clef": _paired_mcnemar(left, right, clef="c_clef", error_bars=True),
            "mcnemar_control_bars_c_clef": _paired_mcnemar(left, right, clef="c_clef", error_bars=False),
            "mcnemar_error_bars_g_f_clef": _paired_mcnemar(left, right, clef="g_f_clef", error_bars=True),
            "mcnemar_control_bars_g_f_clef": _paired_mcnemar(left, right, clef="g_f_clef", error_bars=False),
        }

    # H1
    a0 = _resolve_arm(arm_results, "A0", hyps["H1"].get("dataset"))
    a1_h1 = _resolve_arm(arm_results, "A1", hyps["H1"].get("dataset"))
    if not a0 or not a1_h1:
        decisions["H1"] = pending("H1", "A0 and A1 results required")
    elif _arm_ready(a0) or _arm_ready(a1_h1):
        decisions["H1"] = pending("H1", _arm_ready(a0) or _arm_ready(a1_h1) or "ineligible")
    else:
        f0 = _fraction_from_arm_recall(a0)
        f1 = _fraction_from_arm_recall(a1_h1)
        if f0 is None or f1 is None:
            decisions["H1"] = pending("H1", "recall counts missing")
        else:
            delta = f1 - f0
            accept = delta >= Fraction(15, 100)
            decided = {
                "status": "accept" if accept else "reject",
                "delta_recall": float(delta),
                "A0_recall": float(f0),
                "A1_recall": float(f1),
                **mcnemar_block(a0, a1_h1),
                "c_clef_breakdown": {"A0": _clef_breakdown(a0), "A1": _clef_breakdown(a1_h1)},
                "clustered_ci": {
                    "A0": (a0.get("metrics") or {}).get("recall_bootstrap_ci"),
                    "A1": (a1_h1.get("metrics") or {}).get("recall_bootstrap_ci"),
                },
                "fallback": None if accept else hyps["H1"].get("fallback"),
                "accept_if": hyps["H1"].get("accept_if"),
            }
            if not allow_partial_cohort and (
                not _cohort_ok("H1", a0) or not _cohort_ok("H1", a1_h1) or not _paired_keys_match(a0, a1_h1)
            ):
                decisions["H1"] = pending("H1", "incomplete_cohort_pilot", decided)
            else:
                decisions["H1"] = decided

    a1_h2 = _resolve_arm(arm_results, "A1", hyps["H2"].get("dataset"))
    a2 = _resolve_arm(arm_results, "A2", hyps["H2"].get("dataset"))
    if not a1_h2 or not a2:
        decisions["H2"] = pending("H2", "A1 and A2 results required")
    elif _arm_ready(a1_h2) or _arm_ready(a2):
        decisions["H2"] = pending("H2", _arm_ready(a1_h2) or _arm_ready(a2) or "ineligible")
    else:
        f1 = _fraction_from_arm_recall(a1_h2)
        f2 = _fraction_from_arm_recall(a2)
        if f1 is None or f2 is None:
            decisions["H2"] = pending("H2", "recall counts missing")
        else:
            delta = f2 - f1
            accept = delta >= Fraction(20, 100)
            decided = {
                "status": "accept" if accept else "reject",
                "delta_recall": float(delta),
                "A1_recall": float(f1),
                "A2_recall": float(f2),
                **mcnemar_block(a1_h2, a2),
                "c_clef_breakdown": {"A1": _clef_breakdown(a1_h2), "A2": _clef_breakdown(a2)},
                "fallback": None if accept else hyps["H2"].get("fallback"),
                "accept_if": hyps["H2"].get("accept_if"),
                "power_warnings": [protocol.get("power_limits", {}).get("h2_power")]
                if isinstance(protocol.get("power_limits"), dict) and protocol.get("power_limits", {}).get("h2_power")
                else [],
            }
            if not allow_partial_cohort and (
                not _cohort_ok("H2", a1_h2) or not _cohort_ok("H2", a2) or not _paired_keys_match(a1_h2, a2)
            ):
                decisions["H2"] = pending("H2", "incomplete_cohort_pilot", decided)
            else:
                decisions["H2"] = decided

    r0_h3 = _resolve_arm(arm_results, "R0", hyps["H3"].get("dataset"))
    r1 = _resolve_arm(arm_results, "R1", hyps["H3"].get("dataset"))
    if not r0_h3 or not r1:
        decisions["H3"] = pending("H3", "R0 and R1 results required")
    elif _arm_ready(r0_h3) or _arm_ready(r1):
        decisions["H3"] = pending("H3", _arm_ready(r0_h3) or _arm_ready(r1) or "ineligible")
    else:
        w0 = _arm_metric(r0_h3, "wrong_bars")
        w1 = _arm_metric(r1, "wrong_bars")
        t0 = r0_h3.get("total_tokens")
        if t0 is None:
            t0 = _token_total((r0_h3.get("tokens") or {}).get("effective_tokens"))
        t1 = r1.get("total_tokens")
        if t1 is None:
            t1 = _token_total((r1.get("tokens") or {}).get("effective_tokens"))
        if w0 is None or w1 is None:
            decisions["H3"] = pending("H3", "wrong_bars missing")
        elif not _h3_tokens_complete(r0_h3) or not _h3_tokens_complete(r1):
            decisions["H3"] = pending("H3", "H3 requires measured positive token coverage on both R0 and R1")
        else:
            w0_i, w1_i, t0_i, t1_i = int(w0), int(w1), int(t0), int(t1)
            accept = (w1_i - w0_i) < 10 and Fraction(t1_i, t0_i) <= Fraction(1, 2)
            decided = {
                "status": "accept" if accept else "reject",
                "wrong_bars_delta": w1_i - w0_i,
                "R0_wrong_bars": w0_i,
                "R1_wrong_bars": w1_i,
                "R0_total_tokens": t0_i,
                "R1_total_tokens": t1_i,
                "token_ratio": float(Fraction(t1_i, t0_i)),
                **mcnemar_block(r0_h3, r1),
                "c_clef_breakdown": {"R0": _clef_breakdown(r0_h3), "R1": _clef_breakdown(r1)},
                "fallback": None if accept else hyps["H3"].get("fallback"),
                "accept_if": hyps["H3"].get("accept_if"),
            }
            if not allow_partial_cohort and (
                not _cohort_ok("H3", r0_h3) or not _cohort_ok("H3", r1) or not _paired_keys_match(r0_h3, r1)
            ):
                decisions["H3"] = pending("H3", "incomplete_cohort_pilot", decided)
            else:
                decisions["H3"] = decided

    r0_h4 = _resolve_arm(arm_results, "R0", hyps["H4"].get("dataset"))
    r3 = _resolve_arm(arm_results, "R3", hyps["H4"].get("dataset"))
    if not r0_h4 or not r3:
        decisions["H4"] = pending("H4", "R0 and R3 results required")
    elif _arm_ready(r0_h4) or _arm_ready(r3):
        decisions["H4"] = pending("H4", _arm_ready(r0_h4) or _arm_ready(r3) or "ineligible")
    else:
        w0 = _arm_metric(r0_h4, "wrong_bars")
        w3 = _arm_metric(r3, "wrong_bars")
        total = _arm_metric(r0_h4, "total_bars") or r0_h4.get("n_bars")
        if w0 is None or w3 is None or not total:
            decisions["H4"] = pending("H4", "wrong_bars or total_bars missing")
        else:
            w0_i, w3_i, total_i = int(w0), int(w3), int(total)
            err_rate = (w0_i / total_i) if total_i else None
            accept = (Fraction(w3_i, w0_i) <= Fraction(1, 2)) if w0_i else w3_i == 0
            warnings = []
            if err_rate is not None and err_rate < 0.40:
                warnings.append("R0.error_rate < 0.40; H4 power is limited")
            decided = {
                "status": "accept" if accept else "reject",
                "R0_wrong_bars": w0_i,
                "R3_wrong_bars": w3_i,
                "ratio": (w3_i / w0_i) if w0_i else None,
                "R0_error_rate": err_rate,
                **mcnemar_block(r0_h4, r3),
                "c_clef_breakdown": {"R0": _clef_breakdown(r0_h4), "R3": _clef_breakdown(r3)},
                "fallback": None if accept else hyps["H4"].get("fallback"),
                "accept_if": hyps["H4"].get("accept_if"),
                "power_warnings": warnings,
            }
            if not allow_partial_cohort and (
                not _cohort_ok("H4", r0_h4) or not _cohort_ok("H4", r3) or not _paired_keys_match(r0_h4, r3)
            ):
                decisions["H4"] = pending("H4", "incomplete_cohort_pilot", decided)
            else:
                decisions["H4"] = decided

    if not h5_result:
        decisions["H5"] = pending("H5", "H5 result required")
    else:
        tp = h5_result.get("tp")
        fn = h5_result.get("fn")
        flagged_clean = h5_result.get("flagged_clean")
        clean_total = h5_result.get("clean_total")
        pages_evaluated = h5_result.get("physical_pages_evaluated")
        if pages_evaluated is None:
            pages_evaluated = h5_result.get("pages_evaluated")
        if pages_evaluated is None:
            pages_evaluated = h5_result.get("pages")
        recall = h5_result.get("recall")
        flag_rate = h5_result.get("flag_rate")
        if pages_evaluated is not None and int(pages_evaluated) == 0:
            decisions["H5"] = pending("H5", "pages_evaluated == 0")
        elif (not allow_partial_cohort) and (
            h5_result.get("dataset") != "first_20_pages_band_2" or int(pages_evaluated or 0) != 20
        ):
            decisions["H5"] = pending("H5", "incomplete_cohort_pilot")
        elif recall is None or flag_rate is None:
            decisions["H5"] = pending("H5", "H5 recall or flag_rate missing")
        elif tp is None or fn is None or flagged_clean is None or clean_total is None:
            if int(pages_evaluated or 0) != 20 and not allow_partial_cohort:
                decisions["H5"] = pending("H5", "incomplete_cohort_pilot")
            else:
                accept = Fraction(str(recall)) >= Fraction(65, 100) and Fraction(str(flag_rate)) <= Fraction(35, 1000)
                decisions["H5"] = {
                    "status": "accept" if accept else "reject",
                    "recall": float(recall),
                    "flag_rate": float(flag_rate),
                    "by_clef_stratum": h5_result.get("by_clef_stratum"),
                    "fallback": None if accept else hyps["H5"].get("fallback"),
                    "accept_if": hyps["H5"].get("accept_if"),
                }
        elif int(tp) + int(fn) == 0 or int(clean_total) == 0:
            decisions["H5"] = pending("H5", "H5 denominators are zero")
        else:
            recall_f = Fraction(int(tp), int(tp) + int(fn))
            flag_f = Fraction(int(flagged_clean), int(clean_total))
            accept = recall_f >= Fraction(65, 100) and flag_f <= Fraction(35, 1000)
            decisions["H5"] = {
                "status": "accept" if accept else "reject",
                "recall": float(recall_f) if recall is None else float(recall),
                "flag_rate": float(flag_f) if flag_rate is None else float(flag_rate),
                "by_clef_stratum": h5_result.get("by_clef_stratum"),
                "fallback": None if accept else hyps["H5"].get("fallback"),
                "accept_if": hyps["H5"].get("accept_if"),
            }

    return {
        "schema_version": SCHEMA_VERSION,
        "protocol_id": protocol.get("protocol_id"),
        "decisions": decisions,
        "arms": {key: {
            "arm_id": val.get("arm_id", key.split("@", 1)[0]),
            "metrics": val.get("metrics"),
            "tokens": val.get("tokens"),
            "by_clef_stratum": val.get("by_clef_stratum"),
            "dataset": val.get("dataset"),
        } for key, val in arm_results.items()},
        "allow_partial_cohort": bool(allow_partial_cohort),
        "h5": h5_result,
        "power_limits": protocol.get("power_limits"),
    }


def render_benchmark_markdown(evaluation: dict[str, Any]) -> str:
    lines = ["# H1–H5 benchmark evaluation", ""]
    lines.append("## Hypothesis Verdicts")
    lines.append("")
    lines.append("| Hypothesis | Status | Detail |")
    lines.append("|---|---|---|")
    for hid in REQUIRED_HYPOTHESES:
        dec = (evaluation.get("decisions") or {}).get(hid) or {}
        detail = dec.get("reason") or dec.get("accept_if") or ""
        if hid == "H1" and dec.get("delta_recall") is not None:
            detail = f"delta_recall={dec['delta_recall']:.4f}"
        elif hid == "H2" and dec.get("delta_recall") is not None:
            detail = f"delta_recall={dec['delta_recall']:.4f}"
        elif hid == "H3" and dec.get("wrong_bars_delta") is not None:
            detail = f"wrong_bars_delta={dec['wrong_bars_delta']}, token_ratio={dec.get('token_ratio')}"
        elif hid == "H4" and dec.get("ratio") is not None:
            detail = f"wrong_bars_ratio={dec['ratio']}"
        elif hid == "H5" and dec.get("recall") is not None:
            detail = f"recall={dec['recall']}, flag_rate={dec.get('flag_rate')}"
        lines.append(f"| {hid} | {dec.get('status', 'pending')} | {detail} |")
    lines.append("")
    lines.append("## Overall")
    lines.append("")
    lines.append("| Arm | Kind | Key metric | Tokens |")
    lines.append("|---|---|---|---|")
    for arm_id, arm in _flatten_arm_results(evaluation.get("arms") or {}).items():
        metrics = arm.get("metrics") or {}
        kind = "audit" if str(arm.get("arm_id") or arm_id).startswith("A") else "reading"
        key = metrics.get("recall") if kind == "audit" else metrics.get("wrong_bars")
        tokens = (arm.get("tokens") or {}).get("effective_tokens")
        if key is None and tokens is None and not metrics:
            key = arm.get("recall") if kind == "audit" else arm.get("wrong_bars")
        lines.append(f"| {arm_id} | {kind} | {key} | {tokens} |")
    lines.append("")
    lines.append("## C-Clef vs G/F-Clef")
    lines.append("")
    lines.append("| Arm | C-clef metric | G/F-clef metric |")
    lines.append("|---|---|---|")
    for arm_id, arm in _flatten_arm_results(evaluation.get("arms") or {}).items():
        strata = arm.get("by_clef_stratum") or {}
        kind = "audit" if str(arm.get("arm_id") or arm_id).startswith("A") else "reading"
        def _metric(block):
            if not isinstance(block, dict):
                return ""
            if kind == "audit":
                return block.get("recall")
            return block.get("wrong_bars")
        lines.append(f"| {arm_id} | {_metric(strata.get('c_clef'))} | {_metric(strata.get('g_f_clef'))} |")
    lines.append("")
    return "\n".join(lines) + "\n"


def protocol_readiness_counts(protocol: dict[str, Any]) -> dict[str, Any]:
    validate_benchmark_protocol(protocol)
    return {
        "ok": True,
        "protocol_id": protocol["protocol_id"],
        "registered_before_first_run": True,
        "clean_991": {
            "works": protocol["clean_991"]["expected"]["works"],
            "pages": protocol["clean_991"]["expected"]["pages"],
            "systems": protocol["clean_991"]["expected"]["systems"],
            "bars": protocol["clean_991"]["expected"]["bars"],
        },
        "known_79": {
            "error_bars": protocol["known_79"]["expected_error_bars"],
            "control_bars": protocol["known_79"]["expected_control_bars"],
            "total_bars": protocol["known_79"]["expected_total_bars"],
            "works": protocol["known_79"]["expected_works"],
            "pages": protocol["known_79"]["expected_pages"],
        },
        "planted_400": {
            "total_bars": protocol["planted_400"]["total_bars"],
            "quotas": protocol["planted_400"]["quotas"],
            "min_c_clef_bars": protocol["planted_400"]["min_c_clef_bars"],
        },
        "hypotheses": list(REQUIRED_HYPOTHESES),
        "arms": list(REQUIRED_ARMS),
    }
