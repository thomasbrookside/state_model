#!/usr/bin/env python3
"""Aggregate EPA NPDES E90 violations by county and state using FRS IDs.

Facility coordinates and county assignments are reused from the EPA ECHO
Facilities output. This pipeline writes location partitions for facilities
that have E90 violations into this measure's output directory.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
DATA_DIR = HERE / "data"
RAW_DIR = DATA_DIR / "raw"
OUTPUT_DIR = DATA_DIR / "output"
FACILITIES_ARCHIVE = RAW_DIR / "npdes_downloads.zip"
VIOLATIONS_ARCHIVE = RAW_DIR / "npdes_eff_downloads.zip"
LOCATION_OUTPUT_DIR = HERE.parent / "EPA ECHO Facilities" / "data" / "output" / "locations"
USER_AGENT = "state-model-data-pipeline/0.1 (local research tool)"


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8", newline="\r\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(temp_path, path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def acquire_archive(
    url: str, destination: Path, label: str, *, timeout: int,
    chunk_size: int, max_age_days: int, refresh: bool,
) -> dict[str, Any]:
    """Use a checksum-verified recent ZIP, otherwise replace it atomically."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    metadata_path = destination.with_suffix(".metadata.json")
    if destination.exists() and metadata_path.exists() and not refresh:
        try:
            metadata = read_json(metadata_path, {})
            downloaded_at = datetime.fromisoformat(metadata["downloaded_at_utc"])
            if downloaded_at.tzinfo is None:
                downloaded_at = downloaded_at.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - downloaded_at).total_seconds() / 86400
            digest = sha256_file(destination)
            if (metadata.get("source_url") == url and metadata.get("sha256") == digest
                    and 0 <= age <= max_age_days and zipfile.is_zipfile(destination)):
                return {"filename": destination.name, "source_url": url, "sha256": digest,
                        "retrieved_at_utc": metadata["downloaded_at_utc"],
                        "cache_status": "cache", "cache_age_days": round(age, 2)}
        except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
            pass

    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    temp_path = destination.with_suffix(destination.suffix + ".part")
    error: Exception | None = None
    for attempt in range(1, 4):
        try:
            print(f"Downloading {label} (attempt {attempt}/3)...")
            with urllib.request.urlopen(request, timeout=timeout) as response, temp_path.open("wb") as out:
                while chunk := response.read(chunk_size):
                    out.write(chunk)
            if not zipfile.is_zipfile(temp_path):
                raise ValueError("downloaded response is not a ZIP archive")
            digest = sha256_file(temp_path)
            os.replace(temp_path, destination)
            retrieved = utc_now()
            write_json(metadata_path, {"source_url": url, "sha256": digest, "downloaded_at_utc": retrieved})
            return {"filename": destination.name, "source_url": url, "sha256": digest,
                    "retrieved_at_utc": retrieved, "cache_status": "download", "cache_age_days": 0}
        except (OSError, urllib.error.URLError, ValueError) as exc:
            error = exc
            temp_path.unlink(missing_ok=True)
            if attempt < 3:
                time.sleep(2 * attempt)
    raise RuntimeError(f"Could not download {label}: {error}")


def find_csv(archive: zipfile.ZipFile, filename: str) -> str:
    names = [name for name in archive.namelist() if Path(name).name.casefold() == filename.casefold()]
    if len(names) != 1:
        raise RuntimeError(f"Expected one {filename} in archive, found {len(names)}")
    return names[0]


def rows(archive: zipfile.ZipFile, member: str) -> Iterator[dict[str, str]]:
    with archive.open(member) as binary:
        with io.TextIOWrapper(binary, encoding="utf-8-sig", errors="replace", newline="") as text:
            reader = csv.DictReader(text)
            if not reader.fieldnames:
                raise RuntimeError(f"CSV has no header: {member}")
            for raw in reader:
                yield {str(k or "").strip().upper(): (v or "").strip() for k, v in raw.items()}


def make_database(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA temp_store=FILE")
    conn.executescript("""
        CREATE TABLE permit_facilities (npdes_id TEXT NOT NULL, registry_id TEXT NOT NULL,
            PRIMARY KEY (npdes_id, registry_id));
        CREATE INDEX idx_permit_facilities_registry ON permit_facilities(registry_id);
        CREATE TABLE violations (violation_id TEXT PRIMARY KEY, npdes_id TEXT NOT NULL,
            violation_date TEXT NOT NULL);
        CREATE TABLE locations (registry_id TEXT PRIMARY KEY, facility_name TEXT NOT NULL,
            state_fips TEXT NOT NULL, county_fips TEXT NOT NULL,
            latitude REAL NOT NULL, longitude REAL NOT NULL);
    """)
    return conn


def load_permit_facilities(archive: zipfile.ZipFile, conn: sqlite3.Connection) -> Counter[str]:
    stats: Counter[str] = Counter()
    member = find_csv(archive, "ICIS_FACILITIES.csv")
    batch: list[tuple[str, str]] = []
    for row in rows(archive, member):
        npdes_id, registry_id = row.get("NPDES_ID", ""), row.get("FACILITY_UIN", "")
        if not npdes_id or not registry_id:
            stats["facility_rows_missing_join_key"] += 1
            continue
        batch.append((npdes_id, registry_id))
        if len(batch) >= 20000:
            conn.executemany("INSERT OR IGNORE INTO permit_facilities VALUES (?, ?)", batch)
            stats["facility_rows_read"] += len(batch)
            batch.clear()
    if batch:
        conn.executemany("INSERT OR IGNORE INTO permit_facilities VALUES (?, ?)", batch)
        stats["facility_rows_read"] += len(batch)
    conn.commit()
    stats["unique_permit_registry_pairs"] = conn.execute("SELECT COUNT(*) FROM permit_facilities").fetchone()[0]
    return stats


def load_violations(archive: zipfile.ZipFile, conn: sqlite3.Connection) -> Counter[str]:
    stats: Counter[str] = Counter()
    member = find_csv(archive, "NPDES_EFF_VIOLATIONS.csv")
    batch: list[tuple[str, str, str]] = []
    for row in rows(archive, member):
        stats["effluent_rows_read"] += 1
        if row.get("VIOLATION_CODE", "").upper() != "E90":
            continue
        stats["e90_rows_read"] += 1
        violation_id = row.get("NPDES_VIOLATION_ID", "")
        npdes_id = row.get("NPDES_ID", "")
        violation_date = row.get("MONITORING_PERIOD_END_DATE", "")
        if not violation_id or not npdes_id or not violation_date:
            stats["e90_rows_missing_id_permit_or_date"] += 1
            continue
        batch.append((violation_id, npdes_id, violation_date))
        if len(batch) >= 20000:
            before = conn.total_changes
            conn.executemany("INSERT OR IGNORE INTO violations VALUES (?, ?, ?)", batch)
            stats["duplicate_e90_rows_ignored"] += len(batch) - (conn.total_changes - before)
            batch.clear()
    if batch:
        before = conn.total_changes
        conn.executemany("INSERT OR IGNORE INTO violations VALUES (?, ?, ?)", batch)
        stats["duplicate_e90_rows_ignored"] += len(batch) - (conn.total_changes - before)
    conn.commit()
    stats["unique_e90_violations"] = conn.execute("SELECT COUNT(*) FROM violations").fetchone()[0]
    return stats


def load_existing_locations(conn: sqlite3.Connection) -> int:
    if not LOCATION_OUTPUT_DIR.is_dir():
        raise RuntimeError(
            f"Existing ECHO location partitions are missing: {LOCATION_OUTPUT_DIR}. "
            "Run the EPA ECHO Facilities pipeline first so violations can be assigned to counties."
        )
    loaded = 0
    for path in sorted(LOCATION_OUTPUT_DIR.glob("*.json")):
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        for item in payload:
            registry_id = str(item.get("source_id", "")).strip()
            state_fips = str(item.get("state_fips", "")).zfill(2)
            county_fips = str(item.get("county_fips", "")).zfill(5)
            latitude, longitude = item.get("latitude"), item.get("longitude")
            try:
                latitude, longitude = float(latitude), float(longitude)
            except (TypeError, ValueError):
                continue
            if (registry_id and len(state_fips) == 2 and len(county_fips) == 5
                    and -90 <= latitude <= 90 and -180 <= longitude <= 180):
                conn.execute("INSERT OR REPLACE INTO locations VALUES (?, ?, ?, ?, ?, ?)",
                             (registry_id, str(item.get("facility_name") or "EPA facility"),
                              state_fips, county_fips, latitude, longitude))
                loaded += 1
    conn.commit()
    if not loaded:
        raise RuntimeError("Existing ECHO location partitions contain no usable FRS IDs and county FIPS.")
    return loaded


def count_violations(conn: sqlite3.Connection) -> tuple[Counter[str], Counter[str], Counter[tuple[str, int]], Counter[tuple[str, int]], Counter[str]]:
    states: Counter[str] = Counter()
    counties: Counter[str] = Counter()
    state_years: Counter[tuple[str, int]] = Counter()
    county_years: Counter[tuple[str, int]] = Counter()
    stats: Counter[str] = Counter()
    query = """
        SELECT v.violation_id, v.violation_date, pf.registry_id, l.state_fips, l.county_fips
        FROM violations v
        JOIN permit_facilities pf ON pf.npdes_id = v.npdes_id
        LEFT JOIN locations l ON l.registry_id = pf.registry_id
    """
    # permit_facilities has a unique (NPDES ID, FRS ID) key and violations has
    # a unique violation ID, so the join emits each violation/facility pair once.
    for violation_id, date_text, registry_id, state_fips, county_fips in conn.execute(query):
        if not state_fips or not county_fips:
            stats["e90_violations_without_app_county_assignment"] += 1
            continue
        try:
            raw_date = str(date_text).strip()
            parsed_date = None
            for date_format in ("%Y-%m-%d", "%Y%m%d", "%m/%d/%Y", "%Y/%m/%d"):
                try:
                    parsed_date = datetime.strptime(raw_date, date_format)
                    break
                except ValueError:
                    continue
            if parsed_date is None:
                raise ValueError
            year = parsed_date.year
            if not 1800 <= year <= 2200:
                raise ValueError
        except (TypeError, ValueError):
            stats["e90_violations_with_unusable_date"] += 1
            continue
        states[state_fips] += 1
        counties[county_fips] += 1
        state_years[(state_fips, year)] += 1
        county_years[(county_fips, year)] += 1
        stats["e90_violations_included"] += 1
    stats["e90_violations_without_permit_facility_match"] = conn.execute(
        "SELECT COUNT(*) FROM violations v WHERE NOT EXISTS "
        "(SELECT 1 FROM permit_facilities pf WHERE pf.npdes_id = v.npdes_id)"
    ).fetchone()[0]
    return states, counties, state_years, county_years, stats


def write_measure_rows(path: Path, key: str, values: Counter[str], measure_id: str) -> None:
    write_json(path, [
        {"measure_id": measure_id, key: code, "measure_value": count}
        for code, count in sorted(values.items())
    ])


def write_year_rows(path: Path, key: str, values: Counter[tuple[str, int]], measure_id: str) -> None:
    write_json(path, [
        {"measure_id": measure_id, key: code, "measure_year": year, "measure_value": count}
        for (code, year), count in sorted(values.items())
    ])


def write_violation_records(conn: sqlite3.Connection, path: Path) -> int:
    """Write compact event-level records keyed to the FRS Registry ID."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    query = """
        SELECT DISTINCT pf.registry_id, v.violation_id, v.npdes_id, v.violation_date
        FROM violations v
        JOIN permit_facilities pf ON pf.npdes_id = v.npdes_id
        ORDER BY pf.registry_id, v.violation_date, v.violation_id
    """
    count = 0
    with temp_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["registry_id", "npdes_violation_id", "npdes_id", "monitoring_period_end_date"])
        for row in conn.execute(query):
            writer.writerow(row)
            count += 1
    os.replace(temp_path, path)
    return count


def write_location_partitions(conn: sqlite3.Connection, output_dir: Path) -> tuple[int, list[str]]:
    """Write one app-ready location row for each located E90 facility."""
    locations_dir = output_dir / "locations"
    locations_dir.mkdir(parents=True, exist_ok=True)
    for stale in locations_dir.glob("*.json"):
        stale.unlink()
    by_state: dict[str, list[dict[str, Any]]] = {}
    query = """
        SELECT DISTINCT l.registry_id, l.facility_name, l.state_fips, l.county_fips,
                        l.latitude, l.longitude
        FROM violations v
        JOIN permit_facilities pf ON pf.npdes_id = v.npdes_id
        JOIN locations l ON l.registry_id = pf.registry_id
        ORDER BY l.state_fips, l.registry_id
    """
    for registry_id, name, state, county, latitude, longitude in conn.execute(query):
        by_state.setdefault(state, []).append({
            "source_id": registry_id, "facility_name": name,
            "state_fips": state, "county_fips": county,
            "latitude": latitude, "longitude": longitude,
        })
    filenames: list[str] = []
    for state, items in sorted(by_state.items()):
        filename = f"{state}.json"
        write_json(locations_dir / filename, items)
        filenames.append(filename)
    return sum(map(len, by_state.values())), filenames


def run(refresh: bool = False) -> None:
    config = read_json(CONFIG_PATH)
    facilities_meta = acquire_archive(
        config["facilities_url"], FACILITIES_ARCHIVE, "ICIS-NPDES facilities archive",
        timeout=int(config["http_timeout_seconds"]), chunk_size=int(config["download_chunk_bytes"]),
        max_age_days=int(config["cache_max_age_days"]), refresh=refresh,
    )
    violations_meta = acquire_archive(
        config["effluent_violations_url"], VIOLATIONS_ARCHIVE, "ICIS-NPDES effluent violations archive",
        timeout=int(config["http_timeout_seconds"]), chunk_size=int(config["download_chunk_bytes"]),
        max_age_days=int(config["cache_max_age_days"]), refresh=refresh,
    )
    with tempfile.TemporaryDirectory(prefix="echo_e90_") as scratch:
        conn = make_database(Path(scratch) / "e90.sqlite")
        try:
            with zipfile.ZipFile(FACILITIES_ARCHIVE) as archive:
                source_stats = load_permit_facilities(archive, conn)
            with zipfile.ZipFile(VIOLATIONS_ARCHIVE) as archive:
                source_stats.update(load_violations(archive, conn))
            source_stats["existing_echo_facility_locations_loaded"] = load_existing_locations(conn)
            states, counties, state_years, county_years, count_stats = count_violations(conn)
            source_stats.update(count_stats)
            source_stats["event_records_written"] = write_violation_records(
                conn, OUTPUT_DIR / "e90_violations_by_facility.csv"
            )
            location_rows_written, location_files = write_location_partitions(conn, OUTPUT_DIR)
        finally:
            conn.close()

    measure_id = config["measure_id"]
    write_measure_rows(OUTPUT_DIR / "state_counts.json", "state_fips", states, measure_id)
    write_measure_rows(OUTPUT_DIR / "county_counts.json", "county_fips", counties, measure_id)
    write_year_rows(OUTPUT_DIR / "state_counts_by_year.json", "state_fips", state_years, measure_id)
    write_year_rows(OUTPUT_DIR / "county_counts_by_year.json", "county_fips", county_years, measure_id)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    summary = {
        "generated_at_utc": utc_now(),
        "measure_id": measure_id,
        "measure_name": config["measure_name"],
        "definition": "Count of distinct ICIS-NPDES E90 violation IDs assigned to an FRS facility and an existing app county; date is the DMR monitoring period end date.",
        "source": {
            "system": config["source_system"], "source_page": config["source_page"],
            "facilities_archive": facilities_meta, "effluent_violations_archive": violations_meta,
            "join_path": "NPDES_EFF_VIOLATIONS.NPDES_ID -> ICIS_FACILITIES.NPDES_ID -> ICIS_FACILITIES.FACILITY_UIN (FRS ID) -> existing ECHO location source_id",
            "violation_filter": "VIOLATION_CODE = E90",
            "date_field": "MONITORING_PERIOD_END_DATE",
        },
        "counts": dict(sorted(source_stats.items())),
        "state_count_total": sum(states.values()),
        "county_count_total": sum(counties.values()),
        "location_files_created": True,
        "location_rows_written": location_rows_written,
        "location_files": location_files,
        "outputs_updated": [
            str(OUTPUT_DIR / "state_counts.json"), str(OUTPUT_DIR / "county_counts.json"),
            str(OUTPUT_DIR / "state_counts_by_year.json"), str(OUTPUT_DIR / "county_counts_by_year.json"),
            str(OUTPUT_DIR / "e90_violations_by_facility.csv"), str(OUTPUT_DIR / "locations"),
        ],
        "coverage_note": "Counts include E90 records in the EPA bulk extracts that map to the existing ECHO Facilities location partitions; records lacking an FRS mapping or usable county assignment are reported in counts and omitted from geographic totals.",
    }
    write_json(OUTPUT_DIR / "qa_summary.json", summary)
    write_json(OUTPUT_DIR / "manifest.json", {
        "measure_id": measure_id, "measure_name": config["measure_name"],
        "source_system": config["source_system"], "source_page": config["source_page"],
        "generated_at_utc": summary["generated_at_utc"],
        "facilities_archive_sha256": facilities_meta["sha256"],
        "effluent_violations_archive_sha256": violations_meta["sha256"],
        "location_files_created": True, "location_rows_written": location_rows_written,
        "location_files": location_files, "outputs": summary["outputs_updated"],
    })
    print(f"ECHO Effluent Violations complete: {summary['county_count_total']:,} county-assigned E90 records")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true", help="download current EPA archives, ignoring caches")
    args = parser.parse_args()
    try:
        run(refresh=args.refresh)
    except (OSError, RuntimeError, sqlite3.Error, zipfile.BadZipFile, KeyError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
