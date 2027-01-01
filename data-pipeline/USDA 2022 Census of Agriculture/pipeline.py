#!/usr/bin/env python3
"""Aggregate 2022 NASS Quick Stats animal inventories by county and state."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DISCOVERY = HERE / "data" / "discovery"
OUT = HERE / "data" / "output"
COUNTY_SOURCE = DISCOVERY / "quickstats_2022_county_inventory.json"
STATE_SOURCE = DISCOVERY / "quickstats_2022_state_inventory.json"
DISCOVERY_MANIFEST = DISCOVERY / "discovery_manifest.json"

SPECIES_ITEMS = {
    "usda_2022_cattle_inventory": "CATTLE, INCL CALVES - INVENTORY",
    "usda_2022_hog_inventory": "HOGS - INVENTORY",
    "usda_2022_sheep_inventory": "SHEEP, INCL LAMBS - INVENTORY",
    "usda_2022_goat_inventory": "GOATS - INVENTORY",
    "usda_2022_horse_inventory": "EQUINE, HORSES & PONIES - INVENTORY",
}
POULTRY_ITEMS = [
    "CHICKENS, BROILERS - INVENTORY",
    "CHICKENS, LAYERS - INVENTORY",
    "CHICKENS, PULLETS, REPLACEMENT - INVENTORY",
    "CHICKENS, ROOSTERS - INVENTORY",
    "CHUKARS - INVENTORY",
    "DUCKS - INVENTORY",
    "EMUS - INVENTORY",
    "GEESE - INVENTORY",
    "GUINEAS - INVENTORY",
    "OSTRICHES - INVENTORY",
    "PARTRIDGES, HUNGARIAN - INVENTORY",
    "PEAFOWL, HENS & COCKS - INVENTORY",
    "PHEASANTS - INVENTORY",
    "PIGEONS & SQUAB - INVENTORY",
    "POULTRY, OTHER - INVENTORY",
    "QUAIL - INVENTORY",
    "RHEAS - INVENTORY",
    "TURKEYS - INVENTORY",
]
ANIMAL_ITEMS = [
    "ALPACAS - INVENTORY",
    "BISON - INVENTORY",
    "CATTLE, INCL CALVES - INVENTORY",
    "DEER - INVENTORY",
    "ELK - INVENTORY",
    "EQUINE, HORSES & PONIES - INVENTORY",
    "EQUINE, MULES & BURROS & DONKEYS - INVENTORY",
    "GOATS - INVENTORY",
    "HOGS - INVENTORY",
    "LLAMAS - INVENTORY",
    "RABBITS, LIVE - INVENTORY",
    "SHEEP, INCL LAMBS - INVENTORY",
]
MEASURE_ITEMS = {
    **SPECIES_ITEMS,
    "usda_2022_poultry_inventory": POULTRY_ITEMS,
    "usda_2022_animal_inventory": ANIMAL_ITEMS,
}


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def read_json(path: Path) -> Any:
    if not path.is_file():
        raise RuntimeError(f"Required discovery file is missing: {path}; run discover_nass_inventory.bat first")
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any, pretty: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(value, ensure_ascii=False, indent=2 if pretty else None,
                      separators=None if pretty else (",", ":")) + "\n"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def is_total_inventory(row: dict[str, Any]) -> bool:
    return (
        str(row.get("domain_desc", "")).strip().upper() == "TOTAL"
        and str(row.get("domaincat_desc", "")).strip().upper() == "NOT SPECIFIED"
        and "INVENTORY" in str(row.get("short_desc", "")).upper()
        and str(row.get("unit_desc", "")).strip().upper() != "OPERATIONS"
    )


def parse_fips(row: dict[str, Any], state_level: bool = False) -> tuple[str, str] | None:
    state = str(row.get("state_ansi", "")).strip().zfill(2)
    if not re.fullmatch(r"\d{2}", state) or state == "00":
        return None
    if state_level:
        return state, ""
    # NASS leaves county_ansi blank for Alaska; county_code is its published
    # county geography code and corresponds to the state/county FIPS segment.
    county_value = str(row.get("county_ansi", "")).strip() or str(row.get("county_code", "")).strip()
    if not county_value:
        return None
    county = county_value.zfill(3)[-3:]
    # NASS uses county code 998 for other/combined counties, which has no
    # individual county feature in the project's TIGER geography.
    if county in {"000", "998"} or not re.fullmatch(r"\d{3}", county):
        return None
    return state, state + county


def numeric_value(raw: Any) -> tuple[int, bool]:
    value = str(raw or "").strip().replace(",", "")
    if re.fullmatch(r"\d+", value):
        return int(value), False
    # User-approved policy: disclosure-suppressed and nonnumeric values count as zero.
    return 0, bool(value)


def main() -> int:
    county_payload = read_json(COUNTY_SOURCE)
    state_payload = read_json(STATE_SOURCE)
    discovery_manifest = read_json(DISCOVERY_MANIFEST)
    county_records = county_payload.get("data", [])
    state_records = state_payload.get("data", [])
    if not isinstance(county_records, list) or not isinstance(state_records, list):
        raise RuntimeError("A Quick Stats discovery response does not contain a data list")

    wanted_items = {item for items in MEASURE_ITEMS.values()
                    for item in ([items] if isinstance(items, str) else items)}
    county_geos: set[str] = set()
    state_geos: set[str] = set()
    county_values: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    state_values: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    item_county_values: dict[tuple[str, str], int] = defaultdict(int)
    item_state_values: dict[tuple[str, str], int] = defaultdict(int)
    item_suppressed_county: Counter[str] = Counter()
    item_suppressed_state: Counter[str] = Counter()
    skipped_county_geographies = 0
    county_source_rows = 0
    state_source_rows = 0

    for records, state_level in ((county_records, False), (state_records, True)):
        for row in records:
            if not is_total_inventory(row):
                continue
            item = str(row.get("short_desc", "")).strip()
            if item not in wanted_items:
                continue
            geo = parse_fips(row, state_level)
            if geo is None:
                if not state_level:
                    skipped_county_geographies += 1
                continue
            state, county = geo
            value, suppressed = numeric_value(row.get("Value"))
            if state_level:
                state_geos.add(state)
                key = (item, state)
                previous = item_state_values.get(key)
                if previous is not None:
                    raise RuntimeError(f"Duplicate state inventory row for {item} / {state}")
                item_state_values[key] = value
                if suppressed:
                    item_suppressed_state[item] += 1
                state_source_rows += 1
            else:
                county_geos.add(county)
                key = (item, county)
                if key in item_county_values:
                    raise RuntimeError(f"Duplicate county inventory row for {item} / {county}")
                item_county_values[key] = value
                if suppressed:
                    item_suppressed_county[item] += 1
                county_source_rows += 1

    source_items_present = {item for item, _ in item_county_values}
    missing_items = sorted(wanted_items - source_items_present)
    if missing_items:
        raise RuntimeError("Discovery data is missing expected inventory items: " + ", ".join(missing_items))
    state_items_present = {item for item, _ in item_state_values}
    missing_state_items = sorted(wanted_items - state_items_present)
    if missing_state_items:
        raise RuntimeError("Direct state discovery data is missing expected inventory items: " + ", ".join(missing_state_items))

    for measure_id, items in MEASURE_ITEMS.items():
        item_list = [items] if isinstance(items, str) else items
        for item in item_list:
            for county in county_geos:
                county_values[measure_id][county] += item_county_values.get((item, county), 0)
            for state in state_geos:
                state_values[measure_id][state] += item_state_values.get((item, state), 0)

    OUT.mkdir(parents=True, exist_ok=True)
    qa_measures: dict[str, Any] = {}
    output_files: list[str] = []
    for measure_id, items in MEASURE_ITEMS.items():
        item_list = [items] if isinstance(items, str) else items
        county_rows = [{"measure_id": measure_id, "county_fips": fips, "measure_value": value}
                       for fips, value in sorted(county_values[measure_id].items())]
        state_rows = [{"measure_id": measure_id, "state_fips": fips, "measure_value": value}
                      for fips, value in sorted(state_values[measure_id].items())]
        county_path = OUT / f"{measure_id}_county_counts.json"
        state_path = OUT / f"{measure_id}_state_counts.json"
        write_json(county_path, county_rows)
        write_json(state_path, state_rows)
        output_files.extend((county_path.name, state_path.name))
        qa_measures[measure_id] = {
            "source_items": item_list,
            "county_geographies": len(county_rows),
            "state_geographies": len(state_rows),
            "suppressed_county_cells_counted_as_zero": sum(item_suppressed_county[item] for item in item_list),
            "suppressed_state_cells_counted_as_zero": sum(item_suppressed_state[item] for item in item_list),
        }

    source_sha = {
        COUNTY_SOURCE.name: hashlib.sha256(COUNTY_SOURCE.read_bytes()).hexdigest(),
        STATE_SOURCE.name: hashlib.sha256(STATE_SOURCE.read_bytes()).hexdigest(),
    }
    write_json(OUT / "qa_summary.json", {
        "generated_at_utc": now(),
        "source_system": "USDA NASS Quick Stats API",
        "census_year": 2022,
        "api_query": discovery_manifest.get("query", {}),
        "domain_filter": discovery_manifest.get("local_row_filters", {}),
        "source_rows_used": {"county": county_source_rows, "state": state_source_rows},
        "county_rows_excluded_for_nonstandard_geography": skipped_county_geographies,
        "suppression_policy": "Quick Stats disclosure-suppressed values (including (D)) count as zero, per project instruction.",
        "unreported_source_item_geography_policy": "A source item absent for a county/state contributes zero to the composite.",
        "animal_inventory_unit_scope": "Countable animal inventories reported in HEAD or NUMBER; bee colonies are excluded because the unit is colonies.",
        "composites_use_top_level_items_only": True,
        "measures": qa_measures,
    }, pretty=True)
    write_json(OUT / "manifest.json", {
        "generated_at_utc": now(),
        "source": "USDA NASS Quick Stats API; Census of Agriculture 2022",
        "source_api_documentation": "https://quickstats.nass.usda.gov/api",
        "discovery_manifest": str(DISCOVERY_MANIFEST.relative_to(HERE)),
        "source_files_sha256": source_sha,
        "measure_ids": sorted(MEASURE_ITEMS),
        "outputs": sorted(output_files) + ["qa_summary.json"],
    }, pretty=True)
    print(f"Built {len(MEASURE_ITEMS)} fixed 2022 measures from {len(county_geos)} county and {len(state_geos)} state geographies.")
    print(f"Outputs: {OUT}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
