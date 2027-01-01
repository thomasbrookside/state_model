#!/usr/bin/env python3
"""Download 2022 Census county inventory records and summarize available items.

The API key is read from the repository-root NASS_API.txt. The key is never
printed or written into the downloaded response, manifest, or catalog.
"""
from __future__ import annotations

import csv
import hashlib
import json
import argparse
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
KEY_FILE = ROOT / "NASS_API.txt"
OUT = HERE / "data" / "discovery"
BASE = "https://quickstats.nass.usda.gov/api"
PARAMS = {
    "source_desc": "CENSUS",
    "sector_desc": "ANIMALS & PRODUCTS",
    "year": "2022",
    "agg_level_desc": "COUNTY",
    "statisticcat_desc": "INVENTORY",
}
LOCAL_FILTERS = {
    "domain_desc": "TOTAL",
    "domaincat_desc": "NOT SPECIFIED",
    "short_desc": "contains INVENTORY; exclude OPERATIONS WITH INVENTORY",
}
TIMEOUT_SECONDS = 180
MAX_RECORDS = 50_000
STATES = "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split()
USER_AGENT = "state-model-data-pipeline/0.1 (USDA Census inventory discovery)"


def request_json(endpoint: str, key: str, params: dict[str, str]) -> Any:
    query = urllib.parse.urlencode({"key": key, **params})
    request = urllib.request.Request(
        f"{BASE}/{endpoint}/?{query}",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Do not print the URL or exception text; the API key is a query parameter.
        raise RuntimeError(f"NASS API returned HTTP {exc.code} for {endpoint}") from None
    except urllib.error.URLError:
        raise RuntimeError(f"Could not reach the NASS API endpoint {endpoint}") from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError(f"NASS API returned invalid JSON for {endpoint}") from None


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def is_total_inventory(row: dict[str, Any]) -> bool:
    return (
        str(row.get("domain_desc", "")).strip().upper() == "TOTAL"
        and str(row.get("domaincat_desc", "")).strip().upper() == "NOT SPECIFIED"
        and "INVENTORY" in str(row.get("short_desc", "")).upper()
        and str(row.get("unit_desc", "")).strip().upper() != "OPERATIONS"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true", help="redownload state responses already cached locally")
    args = parser.parse_args()
    if not KEY_FILE.is_file():
        raise RuntimeError(f"API key file is missing: {KEY_FILE}")
    key = KEY_FILE.read_text(encoding="utf-8-sig").strip()
    if not key:
        raise RuntimeError("NASS_API.txt is empty")

    OUT.mkdir(parents=True, exist_ok=True)
    state_cache = OUT / "state_cache"
    state_cache.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    state_counts: dict[str, int] = {}
    cache_hits = 0
    for index, state_alpha in enumerate(STATES, 1):
        cache_path = state_cache / f"{state_alpha}.json"
        if cache_path.exists() and not args.refresh:
            cache_hits += 1
            state_result = json.loads(cache_path.read_text(encoding="utf-8"))
            state_records = state_result.get("data", [])
            state_count = int(state_result.get("record_count", len(state_records)))
            print(f"[{index}/{len(STATES)}] {state_alpha}: using {len(state_records)} cached records")
        else:
            state_params = {**PARAMS, "state_alpha": state_alpha}
            print(f"[{index}/{len(STATES)}] Checking {state_alpha}...")
            count_result = request_json("get_counts", key, state_params)
            try:
                state_count = int(count_result["count"])
            except (KeyError, TypeError, ValueError):
                raise RuntimeError(f"NASS get_counts response for {state_alpha} did not include a usable count") from None
            if state_count > MAX_RECORDS:
                raise RuntimeError(f"{state_alpha} alone has {state_count} records, above NASS's {MAX_RECORDS:,}-record limit")
            if state_count == 0:
                state_records = []
                cache_path.write_text(json.dumps({"record_count": 0, "data": []}) + "\n", encoding="utf-8")
                print(f"[{index}/{len(STATES)}] {state_alpha}: no matching records; skipping data request")
                state_counts[state_alpha] = 0
                continue
            print(f"[{index}/{len(STATES)}] {state_alpha}: downloading {state_count} records...")
            state_response = request_json("api_GET", key, {**state_params, "format": "JSON"})
            state_records = state_response.get("data") if isinstance(state_response, dict) else None
            if not isinstance(state_records, list):
                raise RuntimeError(f"NASS api_GET response for {state_alpha} did not contain a data list")
            if len(state_records) != state_count:
                raise RuntimeError(f"NASS count for {state_alpha} was {state_count}, but the response contained {len(state_records)} records")
            cache_path.write_text(json.dumps({"record_count": state_count, "data": state_records},
                                             ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        state_counts[state_alpha] = state_count
        records.extend(state_records)

    source_record_count = len(records)
    records = [row for row in records if is_total_inventory(row)]
    record_count = len(records)
    result = {"data": records}

    print("Discovering direct state-level totals, one state per request...")
    state_level_cache_dir = OUT / "state_level_cache"
    state_level_cache_dir.mkdir(parents=True, exist_ok=True)
    state_level_records: list[dict[str, Any]] = []
    state_level_counts: dict[str, int] = {}
    state_level_cache_hits = 0
    for index, state_alpha in enumerate(STATES, 1):
        cache_path = state_level_cache_dir / f"{state_alpha}.json"
        if cache_path.exists() and not args.refresh:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            rows = cached.get("data", [])
            count = int(cached.get("record_count", len(rows)))
            state_level_cache_hits += 1
            print(f"[{index}/{len(STATES)}] {state_alpha} state total: using {len(rows)} cached records")
        else:
            state_params = {**PARAMS, "agg_level_desc": "STATE", "state_alpha": state_alpha}
            print(f"[{index}/{len(STATES)}] Checking {state_alpha} state total...")
            count_result = request_json("get_counts", key, state_params)
            try:
                count = int(count_result["count"])
            except (KeyError, TypeError, ValueError):
                raise RuntimeError(f"NASS state-level count for {state_alpha} was not usable") from None
            if count > MAX_RECORDS:
                raise RuntimeError(f"{state_alpha} state-level query has {count} records, above NASS's {MAX_RECORDS:,}-record limit")
            if count:
                response = request_json("api_GET", key, {**state_params, "format": "JSON"})
                rows = response.get("data") if isinstance(response, dict) else None
                if not isinstance(rows, list) or len(rows) != count:
                    raise RuntimeError(f"NASS state-level count for {state_alpha} did not match its data response")
            else:
                rows = []
                print(f"[{index}/{len(STATES)}] {state_alpha} state total: no matching records")
            cache_path.write_text(json.dumps({"record_count": count, "data": rows},
                                             ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        state_level_counts[state_alpha] = count
        state_level_records.extend(rows)
    state_level_api_count = sum(state_level_counts.values())
    state_level_records = [row for row in state_level_records if is_total_inventory(row)]
    state_raw_path = OUT / "quickstats_2022_state_inventory.json"
    state_raw_bytes = (json.dumps({"data": state_level_records}, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    state_raw_path.write_bytes(state_raw_bytes)

    item_records: dict[tuple[str, str, str], int] = defaultdict(int)
    item_suppressions: Counter[tuple[str, str, str]] = Counter()
    counties: set[tuple[str, str]] = set()
    states: set[str] = set()
    for row in records:
        key_tuple = (
            str(row.get("commodity_desc", "")),
            str(row.get("short_desc", "")),
            str(row.get("unit_desc", "")),
        )
        item_records[key_tuple] += 1
        value = str(row.get("Value", "")).strip()
        if value and not value.replace(",", "").replace(".", "", 1).isdigit():
            item_suppressions[key_tuple] += 1
        state = str(row.get("state_ansi", "")).strip().zfill(2)
        county = str(row.get("county_ansi", "")).strip().zfill(3)
        if state and state != "00":
            states.add(state)
            if county and county != "000":
                counties.add((state, county))

    raw_path = OUT / "quickstats_2022_county_inventory.json"
    raw_bytes = (json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    raw_path.write_bytes(raw_bytes)
    catalog_path = OUT / "inventory_item_catalog.csv"
    with catalog_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(("commodity_desc", "short_desc", "unit_desc", "record_count", "suppressed_or_non_numeric_count"))
        for item in sorted(item_records):
            writer.writerow((*item, item_records[item], item_suppressions[item]))

    manifest = {
        "source": "USDA NASS Quick Stats API",
        "api_documentation": "https://quickstats.nass.usda.gov/api",
        "query": PARAMS,
        "local_row_filters": LOCAL_FILTERS,
        "retrieved_at_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "api_reported_record_count_before_local_domain_filter": source_record_count,
        "retained_total_domain_record_count": record_count,
        "downloaded_record_count": len(records),
        "state_record_counts": state_counts,
        "cached_state_responses_reused": cache_hits,
        "distinct_inventory_items": len(item_records),
        "states_with_records": len(states),
        "county_geographies_with_records": len(counties),
        "raw_response_file": raw_path.name,
        "raw_response_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "state_level_api_reported_count": state_level_api_count,
        "state_level_retained_total_domain_records": len(state_level_records),
        "state_level_record_counts_by_state": state_level_counts,
        "state_level_cached_responses_reused": state_level_cache_hits,
        "state_level_response_file": state_raw_path.name,
        "state_level_response_sha256": hashlib.sha256(state_raw_bytes).hexdigest(),
        "catalog_file": catalog_path.name,
        "api_key_stored": False,
    }
    write_json(OUT / "discovery_manifest.json", manifest)
    print(f"Wrote {raw_path}")
    print(f"Wrote {catalog_path}")
    print(f"Wrote {OUT / 'discovery_manifest.json'}")
    print(f"Items: {len(item_records)}; states: {len(states)}; county geographies: {len(counties)}")
    print("Review inventory_item_catalog.csv to confirm the exact item labels before measure aggregation.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
