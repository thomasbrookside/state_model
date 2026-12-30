#!/usr/bin/env python3
"""Prepare and optionally Census-geocode ECHO facilities missing coordinates.

The script reads the cached EPA FRS archive, prefers each facility's canonical
FRS address, and uses an ECHO program-link physical address only when the FRS
street address is blank. Identical normalized addresses are submitted once.
All queues, batch files, responses, and joined results stay under data/output/geocoding.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

import pipeline


GEOCODE_DIR = pipeline.OUTPUT_DIR / "geocoding"
BATCH_DIR = GEOCODE_DIR / "batches"
RESPONSE_DIR = GEOCODE_DIR / "responses"
FACILITIES_CSV = GEOCODE_DIR / "facility_queue.csv"
ADDRESS_CSV = GEOCODE_DIR / "unique_address_queue.csv"
RESULTS_CSV = GEOCODE_DIR / "facility_geocoding_results.csv"
SUMMARY_JSON = GEOCODE_DIR / "summary.json"
CENSUS_BATCH_URL = "https://geocoding.geo.census.gov/geocoder/geographies/addressbatch"
MAX_BATCH_ROWS = 10_000


def normalize_address(street: str, city: str, state: str, postal: str) -> str:
    """Stable key that ignores punctuation/case but preserves address tokens."""
    raw = "|".join((street, city, state, postal[:5]))
    return re.sub(r"[^a-z0-9|]", "", raw.casefold())


def address_key(street: str, city: str, state: str, postal: str) -> str:
    normalized = normalize_address(street, city, state, postal)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:20]


def usable_address(street: str, city: str, state: str, postal: str) -> bool:
    return bool(street and state and (city or postal))


def field(row: dict[str, str], name: str) -> str:
    return pipeline.value(row, name)


def prepare() -> dict[str, Any]:
    if not pipeline.ARCHIVE_PATH.exists():
        raise RuntimeError(f"EPA archive is missing: {pipeline.ARCHIVE_PATH}. Run pipeline.py first.")
    GEOCODE_DIR.mkdir(parents=True, exist_ok=True)
    facility_by_id: dict[str, dict[str, str]] = {}
    with zipfile.ZipFile(pipeline.ARCHIVE_PATH) as archive:
        member = pipeline.find_csv_member(archive, "FRS_FACILITIES.csv")
        for row in pipeline.csv_rows(archive, member):
            registry_id = field(row, "REGISTRY_ID")
            if not registry_id:
                continue
            lat = pipeline.parse_coordinate(field(row, "LATITUDE_MEASURE"), -90, 90)
            lon = pipeline.parse_coordinate(field(row, "LONGITUDE_MEASURE"), -180, 180)
            if lat is not None and lon is not None:
                continue
            item = {
                "source_id": registry_id,
                "facility_name": field(row, "FAC_NAME"),
                "frs_street": field(row, "FAC_STREET"),
                "frs_city": field(row, "FAC_CITY"),
                "frs_state": field(row, "FAC_STATE").upper(),
                "frs_county": field(row, "FAC_COUNTY"),
                "frs_postal_code": field(row, "FAC_ZIP"),
                "latitude": "",
                "longitude": "",
                "address_source": "",
                "query_street": "",
                "query_city": "",
                "query_state": "",
                "query_postal_code": "",
                "address_key": "",
                "echo_linked": "false",
            }
            if usable_address(item["frs_street"], item["frs_city"], item["frs_state"], item["frs_postal_code"]):
                item.update({
                    "address_source": "FRS_FACILITY",
                    "query_street": item["frs_street"],
                    "query_city": item["frs_city"],
                    "query_state": item["frs_state"],
                    "query_postal_code": item["frs_postal_code"],
                })
            facility_by_id.setdefault(registry_id, item)

        # Use a program-link address only when the FRS address is incomplete.
        missing_address_ids = {
            registry_id for registry_id, item in facility_by_id.items()
            if not item["address_source"]
        }
        links_member = pipeline.find_csv_member(archive, "FRS_PROGRAM_LINKS.csv")
        for row in pipeline.csv_rows(archive, links_member):
            registry_id = field(row, "REGISTRY_ID")
            facility = facility_by_id.get(registry_id)
            if facility:
                facility["echo_linked"] = "true"
            if registry_id not in missing_address_ids or not facility or facility["address_source"]:
                continue
            street = field(row, "LOCATION_ADDRESS")
            city = field(row, "CITY_NAME")
            state = field(row, "STATE_CODE").upper()
            postal = field(row, "POSTAL_CODE")
            if usable_address(street, city, state, postal):
                facility.update({
                    "address_source": "ECHO_PROGRAM_LINK",
                    "query_street": street,
                    "query_city": city,
                    "query_state": state,
                    "query_postal_code": postal,
                })

    # Match the production measure scope: keep only facilities with an ECHO link.
    facility_by_id = {
        registry_id: item for registry_id, item in facility_by_id.items()
        if item["echo_linked"] == "true"
    }

    for item in facility_by_id.values():
        if usable_address(item["query_street"], item["query_city"], item["query_state"], item["query_postal_code"]):
            item["address_key"] = address_key(
                item["query_street"], item["query_city"], item["query_state"], item["query_postal_code"]
            )
        else:
            item["address_source"] = item["address_source"] or "NO_USABLE_ADDRESS"

    facility_fields = [
        "source_id", "facility_name", "frs_street", "frs_city", "frs_state", "frs_county",
        "frs_postal_code", "latitude", "longitude", "address_source", "query_street",
        "query_city", "query_state", "query_postal_code", "address_key", "echo_linked",
    ]
    with FACILITIES_CSV.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=facility_fields)
        writer.writeheader()
        writer.writerows(facility_by_id[key] for key in sorted(facility_by_id))

    unique: dict[str, dict[str, str]] = {}
    for item in facility_by_id.values():
        key = item["address_key"]
        if key and key not in unique:
            unique[key] = {
                "unique_id": key,
                "street": item["query_street"],
                "city": item["query_city"],
                "state": item["query_state"],
                "zip": item["query_postal_code"],
            }
    address_fields = ["unique_id", "street", "city", "state", "zip"]
    with ADDRESS_CSV.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=address_fields)
        writer.writeheader()
        writer.writerows(unique[key] for key in sorted(unique))

    stats = Counter(item["address_source"] for item in facility_by_id.values())
    result = {
        "generated_at_utc": pipeline.utc_now(),
        "source_archive_sha256": pipeline.sha256_file(pipeline.ARCHIVE_PATH),
        "facilities_missing_valid_coordinate_pair": len(facility_by_id),
        "unique_usable_addresses": len(unique),
        "facility_counts_by_address_source": dict(sorted(stats.items())),
        "census_batch_limit": MAX_BATCH_ROWS,
        "files": {
            "facility_queue": str(FACILITIES_CSV),
            "unique_address_queue": str(ADDRESS_CSV),
            "results": str(RESULTS_CSV),
        },
        "notes": [
            "FRS_FACILITIES address is preferred. An ECHO program-link location address is used when the FRS address is missing or incomplete.",
            "Addresses are deduplicated using normalized street, city, state, and five-digit ZIP; unique_id is a stable hash of that key.",
            "This queue includes facilities without a valid coordinate pair, including facilities without a sufficiently complete address.",
            "Census returned coordinates are approximate address-range interpolations; review match status before accepting.",
        ],
    }
    pipeline.write_json(SUMMARY_JSON, result)
    print(f"Prepared {len(facility_by_id):,} facilities and {len(unique):,} unique usable addresses.")
    print(f"Facility queue: {FACILITIES_CSV}")
    print(f"Census address queue: {ADDRESS_CSV}")
    print(f"Summary: {SUMMARY_JSON}")
    return result


def read_existing_responses() -> dict[str, list[str]]:
    responses: dict[str, list[str]] = {}
    if not RESPONSE_DIR.exists():
        return responses
    for path in RESPONSE_DIR.glob("batch_*.csv"):
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.reader(handle):
                if len(row) >= 3 and row[0] != "Unique ID":
                    responses[row[0]] = row
    return responses


def submit_batches(delay_seconds: float) -> dict[str, Any]:
    if not ADDRESS_CSV.exists():
        prepare()
    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    RESPONSE_DIR.mkdir(parents=True, exist_ok=True)
    with ADDRESS_CSV.open("r", encoding="utf-8-sig", newline="") as handle:
        address_rows = list(csv.DictReader(handle))
    responses = read_existing_responses()
    pending = [row for row in address_rows if row["unique_id"] not in responses]
    submitted = 0
    failed_batches: list[str] = []
    for offset in range(0, len(pending), MAX_BATCH_ROWS):
        rows = pending[offset:offset + MAX_BATCH_ROWS]
        batch_number = offset // MAX_BATCH_ROWS + 1
        input_path = BATCH_DIR / f"batch_{batch_number:05d}_input.csv"
        output_path = RESPONSE_DIR / f"batch_{batch_number:05d}.csv"
        with input_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            for row in rows:
                writer.writerow([row["unique_id"], row["street"], row["city"], row["state"], row["zip"]])
        body = input_path.read_bytes()
        boundary = "----state_model_census_batch"
        payload = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"benchmark\"\r\n\r\n"
            f"Public_AR_Current\r\n--{boundary}\r\nContent-Disposition: form-data; "
            f"name=\"vintage\"\r\n\r\nCurrent_Current\r\n--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"addressFile\"; filename=\"{input_path.name}\"\r\n"
            f"Content-Type: text/csv\r\n\r\n"
        ).encode("utf-8") + body + f"\r\n--{boundary}--\r\n".encode("utf-8")
        request = urllib.request.Request(
            CENSUS_BATCH_URL,
            data=payload,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": pipeline.USER_AGENT},
            method="POST",
        )
        print(f"Submitting Census batch {batch_number} ({len(rows):,} addresses)...")
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                response_bytes = response.read()
            output_path.write_bytes(response_bytes)
            with output_path.open("r", encoding="utf-8-sig", newline="") as handle:
                for row in csv.reader(handle):
                    if row:
                        responses[row[0]] = row
            submitted += len(rows)
        except (OSError, urllib.error.URLError) as exc:
            failed_batches.append(f"{input_path.name}: {exc}")
            print(f"Batch failed; input retained for retry: {input_path.name}: {exc}", file=sys.stderr)
        if delay_seconds > 0 and offset + MAX_BATCH_ROWS < len(pending):
            time.sleep(delay_seconds)
    write_joined_results(responses)
    return {
        "submitted_addresses_this_run": submitted,
        "cached_or_returned_responses": len(responses),
        "failed_batches": failed_batches,
        "results": str(RESULTS_CSV),
    }


def write_joined_results(responses: dict[str, list[str]]) -> None:
    response_fields = [
        "census_match_status", "census_match_type", "census_matched_address", "census_coordinates",
        "census_tigerline_id", "census_tigerline_side", "census_state", "census_county",
        "census_tract", "census_block",
    ]
    facilities: list[dict[str, str]] = []
    with FACILITIES_CSV.open("r", encoding="utf-8-sig", newline="") as handle:
        facilities = list(csv.DictReader(handle))
    fields = [
        "source_id", "facility_name", "address_source", "query_street", "query_city", "query_state",
        "query_postal_code", "frs_county", "address_key", *response_fields,
        "returned_longitude", "returned_latitude", "census_county_fips",
        "tiger_county_fips", "tiger_county_agrees_with_census",
    ]
    tiger_index = None
    if pipeline.TIGER_ARCHIVE_PATH.exists():
        config = pipeline.load_config()
        metadata_path = pipeline.TIGER_ARCHIVE_PATH.with_suffix(".metadata.json")
        metadata = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.exists() else {}
        tiger_index = pipeline.CountySpatialIndex(
            pipeline.TIGER_ARCHIVE_PATH,
            config["county_boundary_basename"],
            pipeline.sha256_file(pipeline.TIGER_ARCHIVE_PATH),
            config,
            metadata.get("downloaded_at_utc", "unknown"),
        )
    with RESULTS_CSV.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for facility in facilities:
            row = {name: facility.get(name, "") for name in fields}
            raw = responses.get(facility["address_key"], []) if facility["address_key"] else []
            # Census batch geographies response: ID, input, match, type, matched address,
            # coordinates, TIGER line ID, side, then state/county/tract/block.
            values = raw[2:] if len(raw) >= 3 else []
            values += [""] * max(0, 10 - len(values))
            for name, value in zip(response_fields, values[:10]):
                row[name] = value
            coordinates = row["census_coordinates"].split(",")
            if len(coordinates) == 2:
                row["returned_longitude"] = coordinates[0].strip()
                row["returned_latitude"] = coordinates[1].strip()
            county = row["census_county"]
            match = re.search(r"\b(\d{3})\b", county)
            state_match = re.search(r"\b(\d{2})\b", row["census_state"])
            if match and state_match:
                row["census_county_fips"] = state_match.group(1) + match.group(1)
            if tiger_index and row["returned_longitude"] and row["returned_latitude"]:
                try:
                    tiger_counties = tiger_index.counties_at(
                        float(row["returned_longitude"]), float(row["returned_latitude"])
                    )
                except ValueError:
                    tiger_counties = set()
                row["tiger_county_fips"] = ";".join(sorted(tiger_counties))
                if row["census_county_fips"] and tiger_counties:
                    row["tiger_county_agrees_with_census"] = str(row["census_county_fips"] in tiger_counties).lower()
            writer.writerow(row)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--submit", action="store_true", help="Submit pending unique addresses to Census after preparing the queues.")
    parser.add_argument("--delay-seconds", type=float, default=1.0, help="Pause between 10,000-row requests (default: 1 second).")
    args = parser.parse_args()
    try:
        prepare()
        if args.submit:
            result = submit_batches(max(0.0, args.delay_seconds))
            print(json.dumps(result, indent=2))
    except (OSError, RuntimeError, sqlite3.Error, ValueError, urllib.error.URLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
