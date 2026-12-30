#!/usr/bin/env python3
"""Count distinct ICIS-Air HPV and FRV cases by state, county, and year."""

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
ARCHIVE_PATH = RAW_DIR / "icis_air_downloads.zip"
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


def acquire_archive(config: dict[str, Any], refresh: bool) -> dict[str, Any]:
    destination = ARCHIVE_PATH
    destination.parent.mkdir(parents=True, exist_ok=True)
    url = config["archive_url"]
    metadata_path = destination.with_suffix(".metadata.json")
    if destination.exists() and metadata_path.exists() and not refresh:
        try:
            metadata = read_json(metadata_path, {})
            downloaded = datetime.fromisoformat(metadata["downloaded_at_utc"])
            if downloaded.tzinfo is None:
                downloaded = downloaded.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - downloaded).total_seconds() / 86400
            digest = sha256_file(destination)
            if (metadata.get("source_url") == url and metadata.get("sha256") == digest
                    and 0 <= age <= int(config["cache_max_age_days"]) and zipfile.is_zipfile(destination)):
                return {"filename": destination.name, "source_url": url, "sha256": digest,
                        "retrieved_at_utc": metadata["downloaded_at_utc"], "cache_status": "cache",
                        "cache_age_days": round(age, 2)}
        except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
            pass
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    temp_path = destination.with_suffix(destination.suffix + ".part")
    error: Exception | None = None
    for attempt in range(1, 4):
        try:
            print(f"Downloading ICIS-Air archive (attempt {attempt}/3)...")
            with urllib.request.urlopen(request, timeout=int(config["http_timeout_seconds"])) as response, temp_path.open("wb") as out:
                while chunk := response.read(int(config["download_chunk_bytes"])):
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
    raise RuntimeError(f"Could not download ICIS-Air archive: {error}")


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
    conn.executescript("""
        CREATE TABLE air_facilities (pgm_sys_id TEXT PRIMARY KEY, registry_id TEXT NOT NULL);
        CREATE INDEX idx_air_facilities_registry ON air_facilities(registry_id);
        CREATE TABLE cases (case_key TEXT PRIMARY KEY, pgm_sys_id TEXT NOT NULL,
            violation_type TEXT NOT NULL, dayzero TEXT, resolved TEXT, frv_date TEXT);
        CREATE TABLE locations (registry_id TEXT PRIMARY KEY, state_fips TEXT NOT NULL, county_fips TEXT NOT NULL);
    """)
    return conn


def load_facilities(archive: zipfile.ZipFile, conn: sqlite3.Connection) -> Counter[str]:
    stats: Counter[str] = Counter()
    member = find_csv(archive, "ICIS-AIR_FACILITIES.csv")
    batch: list[tuple[str, str]] = []
    for row in rows(archive, member):
        stats["facility_rows_read"] += 1
        pgm, registry = row.get("PGM_SYS_ID", ""), row.get("REGISTRY_ID", "")
        if not pgm or not registry:
            stats["facility_rows_missing_join_key"] += 1
            continue
        batch.append((pgm, registry))
        if len(batch) >= 20000:
            conn.executemany("INSERT OR REPLACE INTO air_facilities VALUES (?, ?)", batch)
            batch.clear()
    if batch:
        conn.executemany("INSERT OR REPLACE INTO air_facilities VALUES (?, ?)", batch)
    conn.commit()
    stats["unique_air_program_ids"] = conn.execute("SELECT COUNT(*) FROM air_facilities").fetchone()[0]
    return stats


def load_cases(archive: zipfile.ZipFile, conn: sqlite3.Connection) -> Counter[str]:
    stats: Counter[str] = Counter()
    member = find_csv(archive, "ICIS-AIR_VIOLATION_HISTORY.csv")
    batch: list[tuple[str, str, str, str, str, str]] = []
    for row in rows(archive, member):
        stats["history_rows_read"] += 1
        kind = row.get("ENF_RESPONSE_POLICY_CODE", "").upper()
        if kind not in {"HPV", "FRV"}:
            stats["history_rows_other_policy"] += 1
            continue
        stats[f"{kind.lower()}_rows_read"] += 1
        pgm = row.get("PGM_SYS_ID", "")
        case_id = row.get("COMP_DETERMINATION_UID", "") or row.get("ACTIVITY_ID", "")
        if not pgm or not case_id:
            stats[f"{kind.lower()}_rows_missing_case_or_program_id"] += 1
            continue
        # Use policy + case UID + program ID to avoid collisions while collapsing repeated rows.
        case_key = f"{pgm}|{kind}|{case_id}"
        batch.append((case_key, pgm, kind, row.get("HPV_DAYZERO_DATE", ""),
                      row.get("HPV_RESOLVED_DATE", ""), row.get("EARLIEST_FRV_DETERM_DATE", "")))
        if len(batch) >= 20000:
            conn.executemany("INSERT OR IGNORE INTO cases VALUES (?, ?, ?, ?, ?, ?)", batch)
            batch.clear()
    if batch:
        conn.executemany("INSERT OR IGNORE INTO cases VALUES (?, ?, ?, ?, ?, ?)", batch)
    conn.commit()
    for kind in ("HPV", "FRV"):
        stats[f"unique_{kind.lower()}_cases"] = conn.execute(
            "SELECT COUNT(*) FROM cases WHERE violation_type=?", (kind,)
        ).fetchone()[0]
    return stats


def load_locations(conn: sqlite3.Connection) -> int:
    if not LOCATION_OUTPUT_DIR.is_dir():
        raise RuntimeError(f"Existing ECHO location partitions are missing: {LOCATION_OUTPUT_DIR}. Run EPA ECHO Facilities first.")
    loaded = 0
    for path in sorted(LOCATION_OUTPUT_DIR.glob("*.json")):
        with path.open("r", encoding="utf-8") as handle:
            for item in json.load(handle):
                registry = str(item.get("source_id", "")).strip()
                state = str(item.get("state_fips", "")).zfill(2)
                county = str(item.get("county_fips", "")).zfill(5)
                if registry and len(state) == 2 and len(county) == 5:
                    conn.execute("INSERT OR REPLACE INTO locations VALUES (?, ?, ?)", (registry, state, county))
                    loaded += 1
    conn.commit()
    if not loaded:
        raise RuntimeError("Existing ECHO location partitions contain no usable FRS IDs and county FIPS.")
    return loaded


def parse_date(value: str) -> datetime | None:
    value = (value or "").strip()
    if not value:
        return None
    # EPA's current ICIS-Air extract uses MM-DD-YYYY (for example, 02-28-1997).
    # Retain the other common representations for compatibility with future extracts.
    for fmt in ("%m-%d-%Y", "%m/%d/%Y", "%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            parsed = datetime.strptime(value, fmt)
            return parsed if 1800 <= parsed.year <= 2200 else None
        except ValueError:
            pass
    return None


def count_cases(conn: sqlite3.Connection) -> tuple[dict[str, Counter], Counter[str], dict[str, set[str]], dict[str, set[tuple[str, int]]]]:
    outputs: dict[str, Counter] = {}
    stats: Counter[str] = Counter()
    facility_ids: dict[str, set[str]] = {}
    facility_years: dict[str, set[tuple[str, int]]] = {}
    for kind in ("HPV", "FRV"):
        state_facilities: dict[str, set[str]] = {}
        county_facilities: dict[str, set[str]] = {}
        state_year_facilities: dict[tuple[str, int], set[str]] = {}
        county_year_facilities: dict[tuple[str, int], set[str]] = {}
        facility_ids[kind.lower()] = set()
        facility_years[kind.lower()] = set()
        query = """SELECT c.case_key,c.pgm_sys_id,c.dayzero,c.resolved,c.frv_date,
                          l.state_fips,l.county_fips
                   FROM cases c JOIN air_facilities f ON f.pgm_sys_id=c.pgm_sys_id
                   LEFT JOIN locations l ON l.registry_id=f.registry_id
                   WHERE c.violation_type=?"""
        query = query.replace("l.state_fips,l.county_fips", "l.state_fips,l.county_fips,f.registry_id")
        for case_key, pgm, dayzero, resolved, frv_date, state_fips, county_fips, registry_id in conn.execute(query, (kind,)):
            if not state_fips or not county_fips:
                stats[f"{kind.lower()}_cases_without_app_county_assignment"] += 1
                continue
            if kind == "HPV":
                start, end = parse_date(dayzero), parse_date(resolved)
                if start is None:
                    stats["hpv_cases_missing_or_unusable_dayzero_date"] += 1
                    continue
                if end is None:
                    # Open HPV status is counted in its day-zero year and each later year through the current year.
                    end = datetime.now(timezone.utc).replace(tzinfo=None)
                    stats["hpv_cases_open_at_build_time"] += 1
                if end < start:
                    stats["hpv_cases_resolved_before_dayzero"] += 1
                    continue
                years = range(start.year, end.year + 1)
            else:
                date = parse_date(frv_date)
                if date is None:
                    stats["frv_cases_missing_or_unusable_determination_date"] += 1
                    continue
                years = (date.year,)
            state_facilities.setdefault(state_fips, set()).add(registry_id)
            county_facilities.setdefault(county_fips, set()).add(registry_id)
            facility_ids[kind.lower()].add(registry_id)
            for year in years:
                state_year_facilities.setdefault((state_fips, year), set()).add(registry_id)
                county_year_facilities.setdefault((county_fips, year), set()).add(registry_id)
                facility_years[kind.lower()].add((registry_id, year))
            stats[f"{kind.lower()}_cases_included"] += 1
        stats[f"{kind.lower()}_cases_without_facility_match"] = conn.execute(
            "SELECT COUNT(*) FROM cases c WHERE c.violation_type=? AND NOT EXISTS "
            "(SELECT 1 FROM air_facilities f WHERE f.pgm_sys_id=c.pgm_sys_id)", (kind,)
        ).fetchone()[0]
        outputs[f"{kind.lower()}_state"] = Counter({key: len(value) for key, value in state_facilities.items()})
        outputs[f"{kind.lower()}_county"] = Counter({key: len(value) for key, value in county_facilities.items()})
        outputs[f"{kind.lower()}_state_year"] = Counter({key: len(value) for key, value in state_year_facilities.items()})
        outputs[f"{kind.lower()}_county_year"] = Counter({key: len(value) for key, value in county_year_facilities.items()})
    return outputs, stats, facility_ids, facility_years


def write_measure_rows(path: Path, key: str, values: Counter, measure_id: str) -> None:
    write_json(path, [{"measure_id": measure_id, key: code, "measure_value": count}
                      for code, count in sorted(values.items())])


def write_year_rows(path: Path, key: str, values: Counter, measure_id: str) -> None:
    write_json(path, [{"measure_id": measure_id, key: code, "measure_year": year, "measure_value": count}
                      for (code, year), count in sorted(values.items())])


def run(refresh: bool = False) -> None:
    config = read_json(CONFIG_PATH)
    archive_meta = acquire_archive(config, refresh)
    with tempfile.TemporaryDirectory(prefix="icis_air_violations_") as scratch:
        conn = make_database(Path(scratch) / "air.sqlite")
        try:
            with zipfile.ZipFile(ARCHIVE_PATH) as archive:
                source_stats = load_facilities(archive, conn)
                source_stats.update(load_cases(archive, conn))
            source_stats["existing_echo_facility_locations_loaded"] = load_locations(conn)
            outputs, count_stats, facility_ids, facility_years = count_cases(conn)
            source_stats.update(count_stats)
        finally:
            conn.close()
    outfiles = []
    facility_rows = []
    facility_year_rows = []
    for kind in ("hpv", "frv"):
        measure_id = f"{config['measure_id_prefix']}_{kind}"
        facility_rows.extend({"measure_id": measure_id, "registry_id": registry_id}
                             for registry_id in sorted(facility_ids[kind]))
        facility_year_rows.extend({"measure_id": measure_id, "registry_id": registry_id, "measure_year": year}
                                  for registry_id, year in sorted(facility_years[kind]))
        for suffix, key, writer in (
            ("state_counts.json", "state_fips", write_measure_rows),
            ("county_counts.json", "county_fips", write_measure_rows),
            ("state_counts_by_year.json", "state_fips", write_year_rows),
            ("county_counts_by_year.json", "county_fips", write_year_rows),
        ):
            path = OUTPUT_DIR / kind / suffix
            writer(path, key, outputs[f"{kind}_{'state' if key == 'state_fips' else 'county'}{'_year' if 'by_year' in suffix else ''}"], measure_id)
            outfiles.append(str(path))
    facility_path = OUTPUT_DIR / "facility_registry_ids.json"
    write_json(facility_path, facility_rows)
    outfiles.append(str(facility_path))
    facility_year_path = OUTPUT_DIR / "facility_registry_years.json"
    write_json(facility_year_path, facility_year_rows)
    outfiles.append(str(facility_year_path))
    summary = {
        "generated_at_utc": utc_now(), "measure_ids": ["icis_air_violations_hpv", "icis_air_violations_frv"],
        "source": {"system": config["source_system"], "source_page": config["source_page"],
                   "archive": archive_meta, "facility_join": "ICIS-AIR_VIOLATION_HISTORY.PGM_SYS_ID -> ICIS-AIR_FACILITIES.PGM_SYS_ID -> REGISTRY_ID -> existing ECHO location source_id",
                   "case_key": "PGM_SYS_ID + ENF_RESPONSE_POLICY_CODE + COMP_DETERMINATION_UID (ACTIVITY_ID fallback)",
                   "classification_field": "ENF_RESPONSE_POLICY_CODE",
                   "hpv_year_rule": "Count each facility once in every calendar year touched by its HPV interval from HPV_DAYZERO_DATE through HPV_RESOLVED_DATE inclusive; unresolved cases extend through build year.",
                   "frv_year_rule": "Count each facility once in the year of EARLIEST_FRV_DETERM_DATE."},
        "counts": dict(sorted(source_stats.items())), "location_files_created": False, "outputs_updated": outfiles,
    }
    write_json(OUTPUT_DIR / "qa_summary.json", summary)
    write_json(OUTPUT_DIR / "manifest.json", {"measure_ids": summary["measure_ids"], "source_system": config["source_system"],
               "source_page": config["source_page"], "generated_at_utc": summary["generated_at_utc"],
               "archive_sha256": archive_meta["sha256"], "outputs": outfiles, "location_files_created": False})
    print("ICIS Air Violations complete.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true", help="download current EPA archive, ignoring cache")
    args = parser.parse_args()
    try:
        run(refresh=args.refresh)
    except (OSError, RuntimeError, sqlite3.Error, zipfile.BadZipFile, KeyError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
