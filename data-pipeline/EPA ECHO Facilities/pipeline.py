#!/usr/bin/env python3
"""Build app-ready state, county, and location data from EPA ECHO and Census TIGER.

Downloaded and generated data are stored under this directory's ignored
``data/`` folder, never in Git by default.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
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
ARCHIVE_PATH = RAW_DIR / "frs_downloads.zip"
SHARED_DATA_DIR = HERE.parent / "shared-data"
TIGER_RESOURCE_DIR = SHARED_DATA_DIR / "geography" / "tiger" / "2026"
TIGER_ARCHIVE_PATH = TIGER_RESOURCE_DIR / "tl_2026_us_county.zip"
TIGER_DIR = TIGER_RESOURCE_DIR / "shapefile"
TIGER_MANIFEST_PATH = TIGER_RESOURCE_DIR / "manifest.json"
USER_AGENT = "state-model-data-pipeline/0.1 (local research tool)"


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def load_config() -> dict[str, Any]:
    with CONFIG_PATH.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def download_file(
    url: str,
    destination: Path,
    label: str,
    timeout: int,
    chunk_size: int,
    max_age_days: int,
    refresh: bool,
) -> tuple[Path, str, str, float, str]:
    """Use a verified recent archive, otherwise download and record it."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    metadata_path = destination.with_suffix(".metadata.json")
    if destination.exists() and metadata_path.exists() and not refresh:
        if metadata_path.exists():
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                retrieved_at = metadata.get("downloaded_at_utc") if isinstance(metadata, dict) else None
                if isinstance(metadata, dict) and metadata.get("source_url") == url and retrieved_at:
                    downloaded_at = datetime.fromisoformat(retrieved_at)
                    if downloaded_at.tzinfo is None:
                        downloaded_at = downloaded_at.replace(tzinfo=timezone.utc)
                    age = (datetime.now(timezone.utc) - downloaded_at).total_seconds() / 86400
                    if 0 <= age <= max_age_days:
                        digest = sha256_file(destination)
                        if metadata.get("sha256") == digest:
                            print(f"Using cached {label} ({age:.1f} days old): {destination}")
                            return destination, digest, retrieved_at, age, "cache"
            except (OSError, json.JSONDecodeError):
                pass
            except (TypeError, ValueError):
                pass

    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    temp_path = destination.with_suffix(destination.suffix + ".part")

    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            print(f"Downloading {label} (attempt {attempt}/3)...")
            with urllib.request.urlopen(request, timeout=timeout) as response:
                with temp_path.open("wb") as output:
                    while chunk := response.read(chunk_size):
                        output.write(chunk)
            if not zipfile.is_zipfile(temp_path):
                raise ValueError("Downloaded response is not a valid ZIP archive")
            digest = sha256_file(temp_path)
            os.replace(temp_path, destination)
            retrieved_at = utc_now()
            write_json(metadata_path, {
                "source_url": url,
                "sha256": digest,
                "downloaded_at_utc": retrieved_at,
            })
            return destination, digest, retrieved_at, 0.0, "download"
        except (OSError, urllib.error.URLError, ValueError) as exc:
            last_error = exc
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            if attempt < 3:
                time.sleep(attempt * 2)

    raise RuntimeError(f"Could not download a valid EPA archive: {last_error}")


def find_csv_member(archive: zipfile.ZipFile, wanted_name: str) -> str:
    matches = [
        name for name in archive.namelist()
        if Path(name).name.casefold() == wanted_name.casefold()
    ]
    if len(matches) != 1:
        available = ", ".join(Path(name).name for name in archive.namelist() if name.lower().endswith(".csv"))
        raise RuntimeError(
            f"Expected one {wanted_name} in the EPA archive; found {len(matches)}. "
            f"CSV members: {available or '(none)'}"
        )
    return matches[0]


def csv_rows(archive: zipfile.ZipFile, member: str) -> Iterator[dict[str, str]]:
    """Read CSV directly from the ZIP, avoiding a second uncompressed copy."""
    with archive.open(member, "r") as binary:
        with io.TextIOWrapper(binary, encoding="utf-8-sig", errors="replace", newline="") as text:
            reader = csv.DictReader(text)
            if not reader.fieldnames:
                raise RuntimeError(f"CSV has no header: {member}")
            for raw in reader:
                yield {
                    str(key or "").strip().lstrip("\ufeff").upper(): (value or "").strip()
                    for key, value in raw.items()
                }


def value(row: dict[str, str], key: str) -> str:
    return row.get(key.upper(), "").strip()


def make_database(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA temp_store=FILE")
    conn.executescript(
        """
        CREATE TABLE facilities (
            registry_id TEXT PRIMARY KEY,
            facility_name TEXT NOT NULL,
            state_code TEXT NOT NULL,
            county_name TEXT NOT NULL,
            latitude TEXT NOT NULL,
            longitude TEXT NOT NULL
        );
        CREATE TABLE program_links (
            registry_id TEXT NOT NULL,
            fips_code TEXT NOT NULL,
            PRIMARY KEY (registry_id, fips_code)
        );
        CREATE INDEX idx_links_registry ON program_links(registry_id);
        CREATE TABLE geocoded_locations (
            registry_id TEXT PRIMARY KEY,
            latitude TEXT NOT NULL,
            longitude TEXT NOT NULL,
            match_type TEXT NOT NULL
        );
        """
    )
    return conn


def load_source_tables(archive: zipfile.ZipFile, conn: sqlite3.Connection) -> Counter[str]:
    stats: Counter[str] = Counter()
    facilities_member = find_csv_member(archive, "FRS_FACILITIES.csv")
    links_member = find_csv_member(archive, "FRS_PROGRAM_LINKS.csv")

    print(f"Reading {Path(facilities_member).name}...")
    batch: list[tuple[str, str, str, str, str, str]] = []
    for row in csv_rows(archive, facilities_member):
        registry_id = value(row, "REGISTRY_ID")
        if not registry_id:
            stats["facility_rows_missing_registry_id"] += 1
            continue
        batch.append((
            registry_id,
            value(row, "FAC_NAME"),
            value(row, "FAC_STATE").upper(),
            value(row, "FAC_COUNTY"),
            value(row, "LATITUDE_MEASURE"),
            value(row, "LONGITUDE_MEASURE"),
        ))
        if len(batch) >= 10000:
            before = conn.total_changes
            conn.executemany("INSERT OR IGNORE INTO facilities VALUES (?, ?, ?, ?, ?, ?)", batch)
            stats["duplicate_facility_rows"] += len(batch) - (conn.total_changes - before)
            stats["facility_rows_read"] += len(batch)
            batch.clear()
    if batch:
        before = conn.total_changes
        conn.executemany("INSERT OR IGNORE INTO facilities VALUES (?, ?, ?, ?, ?, ?)", batch)
        stats["duplicate_facility_rows"] += len(batch) - (conn.total_changes - before)
        stats["facility_rows_read"] += len(batch)
    conn.commit()

    print(f"Reading {Path(links_member).name}...")
    batch = []
    for row in csv_rows(archive, links_member):
        registry_id = value(row, "REGISTRY_ID")
        if not registry_id:
            stats["program_link_rows_missing_registry_id"] += 1
            continue
        fips = value(row, "FIPS_CODE")
        batch.append((registry_id, fips))
        if len(batch) >= 20000:
            conn.executemany("INSERT OR IGNORE INTO program_links VALUES (?, ?)", batch)
            stats["program_link_rows_read"] += len(batch)
            batch.clear()
    if batch:
        conn.executemany("INSERT OR IGNORE INTO program_links VALUES (?, ?)", batch)
        stats["program_link_rows_read"] += len(batch)
    conn.commit()
    stats["unique_facility_rows"] = conn.execute("SELECT COUNT(*) FROM facilities").fetchone()[0]
    stats["unique_program_link_fips_pairs"] = conn.execute("SELECT COUNT(*) FROM program_links").fetchone()[0]
    stats["orphan_program_link_registry_ids"] = conn.execute(
        "SELECT COUNT(DISTINCT p.registry_id) FROM program_links p "
        "LEFT JOIN facilities f USING (registry_id) WHERE f.registry_id IS NULL"
    ).fetchone()[0]
    return stats


def load_geocoding_results(conn: sqlite3.Connection, source_sha256: str) -> dict[str, Any]:
    """Load only Census Match rows from results tied to the current EPA archive."""
    result_path = OUTPUT_DIR / "geocoding" / "facility_geocoding_results.csv"
    summary_path = OUTPUT_DIR / "geocoding" / "summary.json"
    metadata: dict[str, Any] = {
        "status": "not_available",
        "result_file": str(result_path),
        "matched_coordinate_pairs_loaded": 0,
        "tie_no_match_and_invalid_rows_ignored": 0,
    }
    if not result_path.exists() or not summary_path.exists():
        print("No current geocoding result found; facilities without source coordinates will be excluded.")
        return metadata
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Geocoding summary cannot be read; ignoring geocoding results: {exc}")
        metadata["status"] = "invalid_summary"
        return metadata
    if summary.get("source_archive_sha256") != source_sha256:
        print("Geocoding results are for a different EPA archive; ignoring them. Rerun geocode_missing_facilities.py.")
        metadata["status"] = "stale_source_archive"
        metadata["geocoding_source_archive_sha256"] = summary.get("source_archive_sha256")
        return metadata

    loaded = ignored = 0
    with result_path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if row.get("census_match_status", "").strip().casefold() != "match":
                ignored += 1
                continue
            latitude = parse_coordinate(row.get("returned_latitude", ""), -90, 90)
            longitude = parse_coordinate(row.get("returned_longitude", ""), -180, 180)
            registry_id = row.get("source_id", "").strip()
            if not registry_id or latitude is None or longitude is None:
                ignored += 1
                continue
            conn.execute(
                "INSERT OR REPLACE INTO geocoded_locations VALUES (?, ?, ?, ?)",
                (registry_id, str(latitude), str(longitude), row.get("census_match_type", "").strip()),
            )
            loaded += 1
    conn.commit()
    metadata.update({
        "status": "loaded",
        "geocoding_source_archive_sha256": source_sha256,
        "matched_coordinate_pairs_loaded": loaded,
        "tie_no_match_and_invalid_rows_ignored": ignored,
    })
    print(f"Loaded {loaded:,} Census matched coordinate pairs; ignored {ignored:,} non-match or invalid rows.")
    return metadata


def normalize_fips(raw: str, state_codes: dict[str, str] | None = None) -> str | None:
    """Normalize numeric county FIPS and EPA's two-letter-state + county form."""
    value = (raw or "").strip().upper()
    if re.fullmatch(r"\d{1,5}", value):
        return value.zfill(5)
    match = re.fullmatch(r"([A-Z]{2})(\d{3})", value)
    if match and state_codes:
        state_fips = state_codes.get(match.group(1))
        if state_fips:
            return state_fips + match.group(2)
    return None


def parse_coordinate(raw: str, lower: float, upper: float) -> float | None:
    if not raw:
        return None
    try:
        number = float(raw)
    except ValueError:
        return None
    if not lower <= number <= upper:
        return None
    return number


class CountySpatialIndex:
    """Point-in-county lookup backed by the Census TIGER county polygons."""

    def __init__(
        self,
        archive_path: Path,
        basename: str,
        archive_sha256: str,
        config: dict[str, Any],
        retrieved_at_utc: str,
    ):
        try:
            import shapefile
            from pyproj import CRS, Transformer
            from shapely.geometry import Point, shape
            from shapely.strtree import STRtree
        except ImportError as exc:
            raise RuntimeError(
                "County boundary processing needs the packages in requirements.txt. "
                "Install them with: python -m pip install -r requirements.txt"
            ) from exc

        TIGER_DIR.mkdir(parents=True, exist_ok=True)
        component_paths = {
            extension: TIGER_DIR / f"{basename}{extension}"
            for extension in (".shp", ".shx", ".dbf", ".prj")
        }
        cached_components = all(path.exists() for path in component_paths.values())
        cached_manifest: dict[str, Any] = {}
        if TIGER_MANIFEST_PATH.exists():
            try:
                cached_manifest = json.loads(TIGER_MANIFEST_PATH.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                cached_manifest = {}
        if cached_components and cached_manifest.get("source_archive_sha256") == archive_sha256:
            print(f"Using shared Census county shapes: {TIGER_DIR}")
        else:
            with zipfile.ZipFile(archive_path) as archive:
                names_by_extension: dict[str, str] = {}
                for name in archive.namelist():
                    path = Path(name)
                    if path.stem.casefold() == basename.casefold() and path.suffix.casefold() in component_paths:
                        names_by_extension[path.suffix.casefold()] = name
                missing = set(component_paths) - names_by_extension.keys()
                if missing:
                    raise RuntimeError(f"TIGER ZIP is missing shapefile components: {', '.join(sorted(missing))}")
                for extension, member in names_by_extension.items():
                    with archive.open(member) as source, component_paths[extension].open("wb") as destination:
                        shutil.copyfileobj(source, destination, length=1024 * 1024)

        prj_path = TIGER_DIR / f"{basename}.prj"
        county_crs = CRS.from_wkt(prj_path.read_text(encoding="utf-8"))
        transformer = Transformer.from_crs("EPSG:4326", county_crs, always_xy=True)
        reader = shapefile.Reader(str(TIGER_DIR / basename))
        fields = [field[0] for field in reader.fields[1:]]
        if "GEOID" not in fields:
            reader.close()
            raise RuntimeError("TIGER county shapefile has no GEOID field")

        self._point_type = Point
        self._transformer = transformer
        self._county_ids: list[str] = []
        self._geometries = []
        geoid_index = fields.index("GEOID")
        try:
            for item in reader.iterShapeRecords():
                county_id = str(item.record[geoid_index]).zfill(5)
                geometry = shape(item.shape.__geo_interface__)
                if geometry.is_empty:
                    continue
                self._county_ids.append(county_id)
                self._geometries.append(geometry)
        finally:
            reader.close()
        if not self._geometries:
            raise RuntimeError("TIGER county shapefile contains no usable county polygons")
        self.county_ids = set(self._county_ids)
        self._tree = STRtree(self._geometries)
        write_json(TIGER_MANIFEST_PATH, {
            "source": "U.S. Census Bureau TIGER/Line Counties",
            "source_url": config["county_boundary_url"],
            "source_page": config["county_boundary_page"],
            "vintage": config["county_boundary_vintage"],
            "source_archive_filename": archive_path.name,
            "source_archive_sha256": archive_sha256,
            "source_retrieved_at_utc": retrieved_at_utc,
            "extracted_components": [str(path.relative_to(TIGER_RESOURCE_DIR)) for path in component_paths.values()],
            "coordinate_reference_system": county_crs.to_string(),
            "county_feature_count": len(self._geometries),
        })

    def counties_at(self, longitude: float, latitude: float) -> set[str]:
        x, y = self._transformer.transform(longitude, latitude)
        point = self._point_type(x, y)
        # `intersects` also catches points exactly on a county boundary; those
        # may match two counties and are resolved with a compatible source FIPS.
        indexes = self._tree.query(point, predicate="intersects")
        return {self._county_ids[int(index)] for index in indexes}


def write_json(path: Path, payload: Any, *, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8", newline="\r\n") as handle:
        if indent is None:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(payload, handle, ensure_ascii=False, indent=indent)
        handle.write("\n")
    os.replace(temp_path, path)


def transform(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    source_meta: dict[str, Any],
    county_index: CountySpatialIndex,
) -> dict[str, Any]:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    state_codes: dict[str, str] = config["state_codes"]
    state_counts: Counter[str] = Counter()
    county_counts: Counter[str] = Counter()
    qa: Counter[str] = Counter()
    locations_dir = OUTPUT_DIR / "locations"
    locations_dir.mkdir(parents=True, exist_ok=True)
    # Remove stale state partitions from a previous successful run. Other
    # files in the output folder are left untouched.
    for stale_partition in locations_dir.glob("*.json"):
        stale_partition.unlink()
    current_state: str | None = None
    current_state_locations: list[dict[str, Any]] = []

    query = """
        SELECT f.registry_id, f.facility_name, f.state_code, f.county_name,
               f.latitude, f.longitude, p.fips_code, g.latitude, g.longitude, g.match_type
        FROM facilities f
        JOIN program_links p ON p.registry_id = f.registry_id
        LEFT JOIN geocoded_locations g ON g.registry_id = f.registry_id
        ORDER BY f.state_code, f.registry_id, p.fips_code
    """
    cursor = conn.execute(query)
    current_id: str | None = None
    facility: dict[str, str] | None = None
    fips_values: set[str] = set()

    def flush_facility() -> None:
        nonlocal current_state, current_state_locations
        if not facility:
            return
        state_code = facility["state_code"]
        state_fips = state_codes.get(state_code)
        if not state_fips:
            qa["linked_facilities_missing_or_unrecognized_state"] += 1
            qa["facilities_without_county_fips"] += 1
            qa["facilities_excluded_from_app_outputs"] += 1
            return

        # Program Links may have multiple rows per facility. Classify their
        # county codes, then use the facility point and TIGER polygons to
        # resolve disagreement or missing codes.
        parsed_fips = {normalize_fips(item, state_codes) for item in fips_values}
        parsed_fips.discard(None)
        normalized_fips = parsed_fips.intersection(county_index.county_ids)
        if parsed_fips - normalized_fips:
            qa["program_link_fips_not_in_tiger_county_boundaries"] += 1
        link_county_fips: str | None = None
        if len(normalized_fips) == 1:
            candidate = next(iter(normalized_fips))
            if candidate[:2] == state_fips:
                link_county_fips = candidate
            else:
                qa["county_fips_state_mismatch"] += 1
        elif len(normalized_fips) > 1:
            qa["conflicting_county_fips"] += 1
        else:
            if parsed_fips:
                qa["county_fips_not_in_tiger_county_boundaries"] += 1
            else:
                qa["missing_or_invalid_county_fips"] += 1

        latitude = parse_coordinate(facility["latitude"], -90, 90)
        longitude = parse_coordinate(facility["longitude"], -180, 180)
        if (latitude is None or longitude is None) and facility.get("geocoded_latitude") is not None:
            geocoded_latitude = parse_coordinate(facility["geocoded_latitude"], -90, 90)
            geocoded_longitude = parse_coordinate(facility["geocoded_longitude"], -180, 180)
            if geocoded_latitude is not None and geocoded_longitude is not None:
                latitude, longitude = geocoded_latitude, geocoded_longitude
                qa["coordinates_added_from_census_match"] += 1
                match_type = facility.get("geocoded_match_type", "")
                qa[f"census_coordinate_match_type_{match_type or 'unknown'}"] += 1
        if latitude is None or longitude is None:
            qa["missing_or_invalid_coordinate_pair"] += 1
            latitude = longitude = None

        tiger_counties: set[str] = set()
        if latitude is not None and longitude is not None:
            tiger_counties = county_index.counties_at(longitude, latitude)
        tiger_in_state = {county for county in tiger_counties if county[:2] == state_fips}

        county_fips: str | None = None
        if len(tiger_in_state) == 1:
            county_fips = next(iter(tiger_in_state))
            qa["county_assigned_by_tiger"] += 1
            if link_county_fips != county_fips:
                if normalized_fips:
                    qa["county_fips_link_disagrees_with_tiger"] += 1
                if normalized_fips != {county_fips}:
                    qa["county_conflict_resolved_by_tiger"] += 1
        elif len(tiger_in_state) > 1:
            # A point on a shared boundary can intersect both county polygons.
            # Use the source FIPS only if it selects one of those polygons.
            compatible_links = normalized_fips.intersection(tiger_in_state)
            if len(compatible_links) == 1:
                county_fips = next(iter(compatible_links))
                qa["county_assigned_from_program_links_on_tiger_boundary"] += 1
            else:
                qa["ambiguous_tiger_boundary_match"] += 1
        else:
            if tiger_counties:
                qa["tiger_county_state_mismatch"] += 1
            if link_county_fips:
                county_fips = link_county_fips
                qa["county_assigned_from_program_links"] += 1

        if county_fips is None:
            qa["facilities_without_county_fips"] += 1
        if latitude is None or longitude is None:
            qa["facilities_without_coordinates"] += 1

        # Only complete facility rows are written to app-ready data files.
        if latitude is None or longitude is None or county_fips is None:
            qa["facilities_excluded_from_app_outputs"] += 1
            return

        state_counts[state_fips] += 1
        county_counts[county_fips] += 1

        if current_state is not None and state_fips != current_state:
            write_json(locations_dir / f"{current_state}.json", current_state_locations, indent=None)
            current_state_locations = []
        current_state = state_fips
        current_state_locations.append({
            # Stable internal surrogate: deterministic UUID, distinct from the
            # source-provided Registry ID, and unchanged across repeat builds.
            "location_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"state-model:{config['source_system']}:{facility['registry_id']}")),
            "source_system": config["source_system"],
            "source_id": facility["registry_id"],
            "facility_name": facility["facility_name"],
            "state_fips": state_fips,
            "county_fips": county_fips,
            "county_name_source": facility["county_name"],
            "latitude": latitude,
            "longitude": longitude,
        })
        qa["linked_facilities_included"] += 1

    for row in cursor:
        registry_id = row[0]
        if registry_id != current_id:
            flush_facility()
            current_id = registry_id
            facility = {
                "registry_id": row[0], "facility_name": row[1], "state_code": row[2],
                "county_name": row[3], "latitude": row[4], "longitude": row[5],
                "geocoded_latitude": row[7], "geocoded_longitude": row[8],
                "geocoded_match_type": row[9],
            }
            fips_values = set()
        if row[6]:
            fips_values.add(row[6])
    flush_facility()
    if current_state is not None:
        write_json(locations_dir / f"{current_state}.json", current_state_locations, indent=None)

    measure_id = config["measure_id"]
    write_json(OUTPUT_DIR / "state_counts.json", [
        {"measure_id": measure_id, "state_fips": fips, "measure_value": count}
        for fips, count in sorted(state_counts.items())
    ])
    write_json(OUTPUT_DIR / "county_counts.json", [
        {"measure_id": measure_id, "county_fips": fips, "measure_value": count}
        for fips, count in sorted(county_counts.items())
    ])

    qa_payload = {
        "generated_at_utc": utc_now(),
        "source_metadata": source_meta,
        "counts": dict(sorted(qa.items())),
        "state_count_total": sum(state_counts.values()),
        "county_count_total": sum(county_counts.values()),
        "facilities_without_coordinates": qa["facilities_without_coordinates"],
        "facilities_without_county_fips": qa["facilities_without_county_fips"],
        "county_unassigned_facilities": qa["facilities_without_county_fips"],
        "app_ready_facilities": qa["linked_facilities_included"],
        "facilities_excluded_from_app_outputs": qa["facilities_excluded_from_app_outputs"],
        "geocoding": source_meta.get("geocoding", {"status": "not_available"}),
        "county_assignment_policy": "Use a unique TIGER county containing the EPA coordinate when it agrees with the facility state; use a compatible program-link FIPS for boundary ambiguity or when no usable TIGER point match exists.",
        "app_output_policy": "Only facilities with a valid latitude/longitude pair and an assigned county FIPS are written to locations and included in state and county counts.",
        "definition": "Distinct EPA FRS Registry IDs present in both FRS_FACILITIES.csv and FRS_PROGRAM_LINKS.csv; each facility counted once.",
        "yearly_results": "Not produced: this source product does not provide a facility effective/end date series.",
    }
    write_json(OUTPUT_DIR / "qa_summary.json", qa_payload)
    write_json(OUTPUT_DIR / "manifest.json", {
        "measure_id": measure_id,
        "measure_name": config["measure_name"],
        "source_system": config["source_system"],
        "source_url": config["source_url"],
        "source_page": config["source_page"],
        "source_archive_sha256": source_meta["sha256"],
        "source_retrieved_at_utc": source_meta["retrieved_at_utc"],
        "source_cache_status": source_meta["cache_status"],
        "source_cache_age_days": source_meta["cache_age_days"],
        "source_cache_max_age_days": source_meta["cache_max_age_days"],
        "county_boundary_url": config["county_boundary_url"],
        "county_boundary_page": config["county_boundary_page"],
        "county_boundary_vintage": config["county_boundary_vintage"],
        "county_boundary_archive_sha256": source_meta["county_boundary_sha256"],
        "county_boundary_retrieved_at_utc": source_meta["county_boundary_retrieved_at_utc"],
        "county_boundary_cache_status": source_meta["county_boundary_cache_status"],
        "county_boundary_cache_age_days": source_meta["county_boundary_cache_age_days"],
        "county_boundary_cache_max_age_days": source_meta["county_boundary_cache_max_age_days"],
        "geocoding": source_meta.get("geocoding", {"status": "not_available"}),
        "generated_at_utc": qa_payload["generated_at_utc"],
        "yearly_results_available": False,
        "location_files": sorted(path.name for path in locations_dir.glob("*.json")),
        "outputs": ["state_counts.json", "county_counts.json", "locations/<state_fips>.json", "qa_summary.json"],
    })
    return qa_payload


def run(refresh: bool) -> None:
    config = load_config()
    timeout = int(config.get("http_timeout_seconds", 60))
    chunk_size = int(config.get("download_chunk_bytes", 1024 * 1024))
    archive_path, digest, retrieved_at, archive_age_days, archive_cache_status = download_file(
        config["source_url"], ARCHIVE_PATH, "EPA ECHO FRS archive", timeout, chunk_size,
        int(config["source_cache_max_age_days"]), refresh,
    )
    tiger_path, tiger_digest, tiger_retrieved_at, tiger_age_days, tiger_cache_status = download_file(
        config["county_boundary_url"], TIGER_ARCHIVE_PATH, "Census TIGER county archive", timeout,
        chunk_size, int(config["county_boundary_cache_max_age_days"]), refresh,
    )
    print("Preparing Census county polygons for coordinate lookup...")
    county_index = CountySpatialIndex(
        tiger_path, config["county_boundary_basename"], tiger_digest, config, tiger_retrieved_at
    )
    source_meta = {
        "archive_filename": archive_path.name,
        "sha256": digest,
        "retrieved_at_utc": retrieved_at,
        "cache_status": archive_cache_status,
        "cache_age_days": round(archive_age_days, 2),
        "cache_max_age_days": int(config["source_cache_max_age_days"]),
        "county_boundary_filename": tiger_path.name,
        "county_boundary_sha256": tiger_digest,
        "county_boundary_retrieved_at_utc": tiger_retrieved_at,
        "county_boundary_cache_status": tiger_cache_status,
        "county_boundary_cache_age_days": round(tiger_age_days, 2),
        "county_boundary_cache_max_age_days": int(config["county_boundary_cache_max_age_days"]),
    }
    with tempfile.TemporaryDirectory(prefix="epa_echo_frs_") as scratch:
        database_path = Path(scratch) / "frs.sqlite"
        conn = make_database(database_path)
        try:
            with zipfile.ZipFile(archive_path) as archive:
                source_stats = load_source_tables(archive, conn)
            source_meta["geocoding"] = load_geocoding_results(conn, digest)
            summary = transform(conn, config, source_meta, county_index)
            summary["counts"].update({f"source_{key}": count for key, count in source_stats.items()})
            write_json(OUTPUT_DIR / "qa_summary.json", summary)
        finally:
            conn.close()
    print(f"Pipeline complete. App-ready files: {OUTPUT_DIR}")
    print(f"Included facilities: {summary['counts'].get('linked_facilities_included', 0):,}")
    print(f"Facilities without coordinates: {summary['facilities_without_coordinates']:,}")
    print(f"Facilities without county FIPS: {summary['facilities_without_county_fips']:,}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="download both source archives again, ignoring their age-based cache",
    )
    args = parser.parse_args()
    try:
        run(refresh=args.refresh)
    except (OSError, RuntimeError, sqlite3.Error, zipfile.BadZipFile) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
