#!/usr/bin/env python3
"""Locally audit ECHO program-link geography against FRS facility geography.

Reads the already-downloaded EPA and Census archives, streams program-link
rows, and writes compact summaries plus capped examples under data/output/audit.
It does not geocode addresses or write back to the main measure outputs.
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
import sys
import tempfile
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import pipeline


AUDIT_DIR = pipeline.OUTPUT_DIR / "audit"
SAMPLES_PER_PROGRAM = 25


def normalized_text(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (raw or "").casefold())


def fips_format(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        return "blank"
    if re.fullmatch(r"\d{5}", value):
        return "five_digit"
    if re.fullmatch(r"\d{1,4}", value):
        return "short_numeric"
    if re.fullmatch(r"[A-Z]{2}\d{3}", value):
        return "state_abbreviation_plus_county_code"
    if re.fullmatch(r"\d+\.0+", value):
        return "decimal_numeric"
    if re.fullmatch(r"\d+", value):
        return "long_numeric"
    return "nonstandard_characters"


def add(counter: Counter[str], key: str, amount: int = 1) -> None:
    counter[key] += amount


def build_facility_index(
    database_path: Path,
    county_index: pipeline.CountySpatialIndex,
) -> tuple[sqlite3.Connection, dict[str, int]]:
    """Store facility addresses and one coordinate-derived county per FRS ID."""
    conn = sqlite3.connect(database_path)
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA temp_store=FILE")
    conn.execute(
        """CREATE TABLE facilities (
            registry_id TEXT PRIMARY KEY,
            facility_name TEXT,
            street TEXT,
            city TEXT,
            state TEXT,
            county TEXT,
            postal_code TEXT,
            latitude REAL,
            longitude REAL,
            point_county_fips TEXT,
            point_county_status TEXT
        )"""
    )
    stats: Counter[str] = Counter()
    with zipfile.ZipFile(pipeline.ARCHIVE_PATH) as archive:
        facilities_member = pipeline.find_csv_member(archive, "FRS_FACILITIES.csv")
        batch: list[tuple[Any, ...]] = []
        for row in pipeline.csv_rows(archive, facilities_member):
            registry_id = pipeline.value(row, "REGISTRY_ID")
            if not registry_id:
                stats["facility_rows_without_registry_id"] += 1
                continue
            latitude = pipeline.parse_coordinate(pipeline.value(row, "LATITUDE_MEASURE"), -90, 90)
            longitude = pipeline.parse_coordinate(pipeline.value(row, "LONGITUDE_MEASURE"), -180, 180)
            point_fips = None
            point_status = "no_coordinates"
            if latitude is not None and longitude is not None:
                matches = county_index.counties_at(longitude, latitude)
                if len(matches) == 1:
                    point_fips = next(iter(matches))
                    point_status = "unique_county"
                    stats["facilities_with_unique_point_county"] += 1
                elif len(matches) > 1:
                    point_status = "multiple_counties_boundary"
                    stats["facilities_on_multiple_county_boundaries"] += 1
                else:
                    point_status = "no_county_polygon_match"
                    stats["valid_coordinates_without_county_polygon_match"] += 1
            else:
                stats["facilities_without_valid_coordinate_pair"] += 1

            batch.append((
                registry_id,
                pipeline.value(row, "FAC_NAME"),
                pipeline.value(row, "FAC_STREET"),
                pipeline.value(row, "FAC_CITY"),
                pipeline.value(row, "FAC_STATE").upper(),
                pipeline.value(row, "FAC_COUNTY"),
                pipeline.value(row, "FAC_ZIP"),
                latitude,
                longitude,
                point_fips,
                point_status,
            ))
            if len(batch) >= 5000:
                before = conn.total_changes
                conn.executemany("INSERT OR IGNORE INTO facilities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", batch)
                stats["duplicate_registry_rows"] += len(batch) - (conn.total_changes - before)
                batch.clear()
        if batch:
            before = conn.total_changes
            conn.executemany("INSERT OR IGNORE INTO facilities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", batch)
            stats["duplicate_registry_rows"] += len(batch) - (conn.total_changes - before)
        conn.commit()
    stats["facility_rows_indexed"] = conn.execute("SELECT COUNT(*) FROM facilities").fetchone()[0]
    return conn, dict(stats)


def audit() -> None:
    if not pipeline.ARCHIVE_PATH.exists():
        raise RuntimeError(f"EPA archive is missing: {pipeline.ARCHIVE_PATH}. Run pipeline.py first.")
    if not pipeline.TIGER_ARCHIVE_PATH.exists():
        raise RuntimeError(
            f"Shared TIGER archive is missing: {pipeline.TIGER_ARCHIVE_PATH}. Run pipeline.py first."
        )

    config = pipeline.load_config()
    tiger_sha = pipeline.sha256_file(pipeline.TIGER_ARCHIVE_PATH)
    tiger_meta_path = pipeline.TIGER_ARCHIVE_PATH.with_suffix(".metadata.json")
    tiger_meta = json.loads(tiger_meta_path.read_text(encoding="utf-8")) if tiger_meta_path.exists() else {}
    county_index = pipeline.CountySpatialIndex(
        pipeline.TIGER_ARCHIVE_PATH,
        config["county_boundary_basename"],
        tiger_sha,
        config,
        tiger_meta.get("downloaded_at_utc", "unknown"),
    )
    with tempfile.NamedTemporaryFile(prefix="frs_geo_audit_", suffix=".sqlite", delete=False) as temp_db:
        database_path = Path(temp_db.name)
    facility_conn, facility_stats = build_facility_index(database_path, county_index)

    by_program: dict[str, Counter[str]] = defaultdict(Counter)
    samples: dict[str, list[dict[str, str]]] = defaultdict(list)
    total: Counter[str] = Counter()
    query = """SELECT facility_name, street, city, state, county, postal_code,
                      point_county_fips, point_county_status
               FROM facilities WHERE registry_id = ?"""

    with zipfile.ZipFile(pipeline.ARCHIVE_PATH) as archive:
        links_member = pipeline.find_csv_member(archive, "FRS_PROGRAM_LINKS.csv")
        for row in pipeline.csv_rows(archive, links_member):
            acronym = pipeline.value(row, "PGM_SYS_ACRNM") or "(blank)"
            program_counts = by_program[acronym]
            total["program_link_rows"] += 1
            program_counts["program_link_rows"] += 1

            registry_id = pipeline.value(row, "REGISTRY_ID")
            facility_row = facility_conn.execute(query, (registry_id,)).fetchone() if registry_id else None
            if facility_row is None:
                total["orphan_program_link_rows"] += 1
                program_counts["orphan_program_link_rows"] += 1
                continue
            total["program_link_rows_with_facility"] += 1
            program_counts["program_link_rows_with_facility"] += 1
            (
                fac_name, fac_street, fac_city, fac_state, fac_county, fac_zip,
                point_fips, point_status,
            ) = facility_row

            raw_fips = pipeline.value(row, "FIPS_CODE")
            parsed_fips = pipeline.normalize_fips(raw_fips, config["state_codes"])
            normalized_fips = parsed_fips if parsed_fips in county_index.county_ids else None
            code_format = fips_format(raw_fips)
            add(program_counts, f"fips_format_{code_format}")
            add(total, f"fips_format_{code_format}")
            if parsed_fips is not None and normalized_fips is None:
                add(program_counts, "fips_not_in_tiger_county_boundaries")
                add(total, "fips_not_in_tiger_county_boundaries")
            if parsed_fips is None:
                add(program_counts, "fips_unusable")
                add(total, "fips_unusable")
            else:
                if normalized_fips is not None:
                    add(program_counts, "fips_usable_after_normalization")
                    add(total, "fips_usable_after_normalization")
                if len(raw_fips.strip()) < 5 and raw_fips.strip().isdigit():
                    add(program_counts, "fips_recovered_by_zero_padding")
                    add(total, "fips_recovered_by_zero_padding")

            program_state = pipeline.value(row, "STATE_CODE").upper()
            program_county = pipeline.value(row, "COUNTY_NAME")
            program_street = pipeline.value(row, "LOCATION_ADDRESS")
            program_city = pipeline.value(row, "CITY_NAME")
            program_zip = pipeline.value(row, "POSTAL_CODE")

            state_match = bool(program_state and fac_state and program_state == fac_state)
            if state_match:
                add(program_counts, "program_state_matches_facility_state")
                add(total, "program_state_matches_facility_state")
            elif program_state and fac_state:
                add(program_counts, "program_state_differs_from_facility_state")
                add(total, "program_state_differs_from_facility_state")

            street_match = bool(normalized_text(program_street) and normalized_text(program_street) == normalized_text(fac_street))
            city_match = bool(normalized_text(program_city) and normalized_text(program_city) == normalized_text(fac_city))
            county_match = bool(normalized_text(program_county) and normalized_text(program_county) == normalized_text(fac_county))
            zip_match = bool(program_zip and fac_zip and program_zip[:5] == fac_zip[:5])
            for field, program_value, facility_value, match in (
                ("street", program_street, fac_street, street_match),
                ("city", program_city, fac_city, city_match),
                ("county_name", program_county, fac_county, county_match),
                ("postal_code", program_zip, fac_zip, zip_match),
            ):
                if program_value and facility_value:
                    key = f"{field}_normalized_match" if match else f"{field}_normalized_mismatch"
                    add(program_counts, key)
                    add(total, key)

            point_fips_match = bool(normalized_fips and point_fips and normalized_fips == point_fips)
            point_fips_disagrees = bool(normalized_fips and point_fips and normalized_fips != point_fips)
            if point_status == "unique_county":
                add(program_counts, "rows_with_unique_coordinate_county")
                add(total, "rows_with_unique_coordinate_county")
                key = "program_fips_matches_coordinate_county" if point_fips_match else "program_fips_disagrees_with_coordinate_county"
                if normalized_fips is None:
                    key = "program_fips_missing_with_coordinate_county"
                add(program_counts, key)
                add(total, key)
            else:
                add(program_counts, f"coordinate_status_{point_status}")
                add(total, f"coordinate_status_{point_status}")

            program_fips_state_match = bool(normalized_fips and fac_state and normalized_fips[:2] == config["state_codes"].get(fac_state))
            if normalized_fips and fac_state:
                key = "program_fips_state_matches_facility" if program_fips_state_match else "program_fips_state_differs_from_facility"
                add(program_counts, key)
                add(total, key)

            discrepant = (
                normalized_fips is None
                or (normalized_fips and fac_state and not program_fips_state_match)
                or point_fips_disagrees
                or (program_state and fac_state and not state_match)
                or (program_street and fac_street and not street_match)
                or (program_city and fac_city and not city_match)
                or (program_county and fac_county and not county_match)
                or (program_zip and fac_zip and not zip_match)
            )
            if discrepant and len(samples[acronym]) < SAMPLES_PER_PROGRAM:
                samples[acronym].append({
                    "program_acronym": acronym,
                    "program_system_id": pipeline.value(row, "PGM_SYS_ID"),
                    "registry_id": registry_id,
                    "program_location_address": program_street,
                    "program_city": program_city,
                    "program_county": program_county,
                    "program_fips_raw": raw_fips,
                    "program_fips_normalized": parsed_fips or "",
                    "program_state": program_state,
                    "program_postal_code": program_zip,
                    "frs_facility_name": fac_name or "",
                    "frs_street": fac_street or "",
                    "frs_city": fac_city or "",
                    "frs_county": fac_county or "",
                    "frs_state": fac_state or "",
                    "frs_postal_code": fac_zip or "",
                    "frs_coordinate_county_fips": point_fips or "",
                    "coordinate_match_status": point_status,
                })

    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    summary_path = AUDIT_DIR / "program_geography_summary.json"
    examples_path = AUDIT_DIR / "program_geography_examples.csv"
    result = {
        "generated_at_utc": pipeline.utc_now(),
        "source_archive_sha256": pipeline.sha256_file(pipeline.ARCHIVE_PATH),
        "county_boundary_archive_sha256": tiger_sha,
        "county_boundary_vintage": config["county_boundary_vintage"],
        "facility_index": facility_stats,
        "overall": dict(sorted(total.items())),
        "by_program_acronym": {
            program: dict(sorted(counts.items())) for program, counts in sorted(by_program.items())
        },
        "example_limit_per_program": SAMPLES_PER_PROGRAM,
        "notes": [
            "FIPS strings use the production parser: numeric codes are zero-padded, and two-letter state plus three-digit county codes are expanded with state FIPS.",
            "Address comparisons only normalize case, whitespace, and punctuation; abbreviations and suite details are not reconciled.",
            "Coordinate county is derived from the facility's EPA latitude/longitude and Census TIGER polygons.",
            "Examples are capped at 25 discrepant program rows per acronym; counts cover all rows.",
        ],
    }
    with summary_path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    if samples:
        fieldnames = list(next(iter(next(iter(samples.values())))).keys())
    else:
        fieldnames = ["program_acronym", "registry_id"]
    with examples_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for program in sorted(samples):
            writer.writerows(samples[program])
    facility_conn.close()
    database_path.unlink(missing_ok=True)
    print(f"Program geography audit complete: {summary_path}")
    print(f"Discrepant sample rows: {examples_path}")
    print(f"Program-link rows audited: {total['program_link_rows']:,}")
    print(f"Rows with a usable FIPS after normalization: {total['fips_usable_after_normalization']:,}")
    print(f"Rows where program FIPS disagrees with coordinate county: {total['program_fips_disagrees_with_coordinate_county']:,}")


def main() -> int:
    try:
        audit()
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
