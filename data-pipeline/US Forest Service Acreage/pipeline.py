#!/usr/bin/env python3
"""Build current Forest Service owned and National Grasslands acreage totals."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DATA = HERE / "data"
RAW = DATA / "raw"
OUT = DATA / "output"
SERVICE = "https://apps.fs.usda.gov/ArcX/rest/services/EDW/EDW_LandsAreaStatistics_01/MapServer/0/query"
USER_AGENT = "state-model-data-pipeline/0.1 (local research tool)"

STATE_FIPS = {
    "alabama":"01", "alaska":"02", "arizona":"04", "arkansas":"05", "california":"06", "colorado":"08", "connecticut":"09", "delaware":"10", "district of columbia":"11", "florida":"12", "georgia":"13", "hawaii":"15", "idaho":"16", "illinois":"17", "indiana":"18", "iowa":"19", "kansas":"20", "kentucky":"21", "louisiana":"22", "maine":"23", "maryland":"24", "massachusetts":"25", "michigan":"26", "minnesota":"27", "mississippi":"28", "missouri":"29", "montana":"30", "nebraska":"31", "nevada":"32", "new hampshire":"33", "new jersey":"34", "new mexico":"35", "new york":"36", "north carolina":"37", "north dakota":"38", "ohio":"39", "oklahoma":"40", "oregon":"41", "pennsylvania":"42", "rhode island":"44", "south carolina":"45", "south dakota":"46", "tennessee":"47", "texas":"48", "utah":"49", "vermont":"50", "virginia":"51", "washington":"53", "west virginia":"54", "wisconsin":"55", "wyoming":"56", "puerto rico":"72", "guam":"66", "virgin islands":"78", "united states virgin islands":"78"
}


def norm(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    value = value.casefold().replace("&", " and ")
    value = re.sub(r"[^a-z0-9]+", " ", value)
    value = re.sub(r"\b(county|parish|borough|municipality|census area|municipio|city and borough)\b", " ", value)
    return " ".join(value.split())


def county_lookup(path: Path):
    try:
        import shapefile
        from shapely.geometry import shape
    except ImportError as exc:
        raise RuntimeError('Install the Forest Service pipeline dependencies with: python -m pip install -r "data-pipeline/EPA ECHO Facilities/requirements.txt"') from exc
    lookup: dict[tuple[str, str], str] = {}
    geometries: dict[str, list[tuple[str, Any]]] = {}
    reader = shapefile.Reader(str(path.with_suffix(".shp")), encoding="utf-8")
    try:
        for item in reader.iterShapeRecords():
            row = item.record
            state = str(row["STATEFP"]).zfill(2)
            fips = state + str(row["COUNTYFP"]).zfill(3)
            lookup[(state, norm(str(row["NAME"])))] = fips
            geometries.setdefault(state, []).append((fips, shape(item.shape.__geo_interface__)))
    finally:
        reader.close()
    return lookup, geometries


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def fetch(refresh: bool) -> tuple[Path, str, str]:
    RAW.mkdir(parents=True, exist_ok=True)
    cache = RAW / "forest_service_acreage_features.json"
    fresh = cache.exists() and datetime.now(timezone.utc) - datetime.fromtimestamp(cache.stat().st_mtime, timezone.utc) < timedelta(days=365)
    if fresh and not refresh:
        return cache, sha256_file(cache), "cache"
    temp = cache.with_suffix(".json.tmp")
    offset = 0
    page_size = 500
    total = 0
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as output:
            output.write("[")
            while True:
                params = {
                    "f": "geojson", "where": "ownerclassification = 'USDA FOREST SERVICE'",
                    "outFields": "gis_acres,nfslandunittype,nfslandunitname,countyname,statename,ownerclassification",
                    "returnGeometry": "true", "outSR": "4326", "resultRecordCount": str(page_size), "resultOffset": str(offset),
                    "orderByFields": "objectid"
                }
                request = urllib.request.Request(SERVICE + "?" + urllib.parse.urlencode(params), headers={"User-Agent": USER_AGENT})
                payload = None
                last_error = "unknown query error"
                for attempt in range(5):
                    try:
                        with urllib.request.urlopen(request, timeout=180) as response:
                            payload = json.load(response)
                        break
                    except urllib.error.HTTPError as exc:
                        details = exc.read(1200).decode("utf-8", errors="replace")
                        last_error = f"HTTP {exc.code}: {details}"
                        if exc.code not in (429, 500, 502, 503, 504) or attempt == 4:
                            raise RuntimeError(f"Forest Service query failed at resultOffset={offset}: {last_error}") from exc
                    except urllib.error.URLError as exc:
                        last_error = str(exc.reason)
                        if attempt == 4:
                            raise RuntimeError(f"Forest Service query failed at resultOffset={offset}: {last_error}") from exc
                    time.sleep(min(2 ** attempt, 16))
                if payload is None:
                    raise RuntimeError(f"Forest Service query failed at resultOffset={offset}: {last_error}")
                if payload.get("error"):
                    raise RuntimeError(f"Forest Service query error at resultOffset={offset}: {payload['error']}")
                features = payload.get("features", [])
                for feature in features:
                    if total:
                        output.write(",")
                    output.write(json.dumps(feature, separators=(",", ":"), ensure_ascii=False))
                    total += 1
                print(f"Fetched Forest Service features through offset {offset:,} ({total:,} total).", file=sys.stderr, flush=True)
                if not features or len(features) < page_size:
                    break
                offset += len(features)
            output.write("]\n")
        os.replace(temp, cache)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    return cache, sha256_file(cache), "download"


def iter_json_array(path: Path):
    """Stream an on-disk JSON array without loading the full geometry layer."""
    decoder = json.JSONDecoder()
    with path.open("r", encoding="utf-8") as handle:
        buffer = handle.read(4 * 1024 * 1024)
        position = 0
        started = False
        while True:
            while position < len(buffer) and buffer[position].isspace():
                position += 1
            if not started:
                if position >= len(buffer):
                    buffer = handle.read(4 * 1024 * 1024)
                    position = 0
                    if not buffer:
                        return
                    continue
                if buffer[position] != "[":
                    raise ValueError(f"Expected a JSON array in {path}")
                position += 1
                started = True
                continue
            while position < len(buffer) and (buffer[position].isspace() or buffer[position] == ","):
                position += 1
            if position >= len(buffer):
                buffer = handle.read(4 * 1024 * 1024)
                position = 0
                if not buffer:
                    raise ValueError(f"Unexpected end of JSON array in {path}")
                continue
            if buffer[position] == "]":
                return
            try:
                value, end = decoder.raw_decode(buffer, position)
            except json.JSONDecodeError:
                more = handle.read(4 * 1024 * 1024)
                if not more:
                    raise
                buffer = buffer[position:] + more
                position = 0
                continue
            yield value
            position = end
            if position > 2 * 1024 * 1024:
                buffer = buffer[position:]
                position = 0


def write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, separators=(",", ":"), ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true", help="refresh cached Forest Service features")
    args = parser.parse_args()
    county_dbf = ROOT / "data-pipeline" / "shared-data" / "geography" / "tiger" / "2026" / "shapefile" / "tl_2026_us_county.dbf"
    if not county_dbf.is_file():
        raise RuntimeError(f"Shared Census TIGER county DBF is missing: {county_dbf}")
    lookup, county_geometries = county_lookup(county_dbf)
    source_path, digest, cache_status = fetch(args.refresh)
    try:
        from shapely.geometry import mapping, shape
    except ImportError as exc:
        raise RuntimeError('Install the Forest Service pipeline dependencies with: python -m pip install -r "data-pipeline/EPA ECHO Facilities/requirements.txt"') from exc
    measures = {"forest_service_owned_acres": Counter(), "national_grasslands_acres": Counter()}
    unmatched = []
    OUT.mkdir(parents=True, exist_ok=True)
    polygon_root = OUT / "polygons"
    for measure_id in measures:
        measure_dir = polygon_root / measure_id
        measure_dir.mkdir(parents=True, exist_ok=True)
        for old in measure_dir.glob("*.jsonl"):
            old.unlink()
    polygon_handles: OrderedDict[tuple[str, str], Any] = OrderedDict()
    geometry_rows = 0
    source_rows = 0
    try:
        for feature in iter_json_array(source_path):
            source_rows += 1
            row = feature.get("properties", {})
            geometry = feature.get("geometry")
            state = STATE_FIPS.get(norm(str(row.get("statename") or "")))
            county = norm(str(row.get("countyname") or ""))
            if state == "09" and county == "south central regional council of government":
                county = "south central connecticut"
            elif state == "09" and county == "naugatuck valley council of government":
                county = "naugatuck valley"
            fips = lookup.get((state, county)) if state else None
            acres = row.get("gis_acres")
            if acres is None:
                unmatched.append({"state": row.get("statename"), "county": row.get("countyname")})
                continue
            value = float(acres)
            grassland = "grassland" in norm(str(row.get("nfslandunittype") or ""))
            work_items = []
            if fips:
                work_items = [(fips, value, geometry)]
            elif state and geometry:
                source_geometry = shape(geometry)
                overlaps = []
                for candidate_fips, county_geometry in county_geometries.get(state, []):
                    intersection = source_geometry.intersection(county_geometry)
                    if not intersection.is_empty and intersection.area > 0:
                        overlaps.append((candidate_fips, intersection))
                overlap_area = sum(intersection.area for _, intersection in overlaps)
                if overlap_area > 0:
                    work_items = [(candidate_fips, value * intersection.area / overlap_area, mapping(intersection))
                                  for candidate_fips, intersection in overlaps]
            if not work_items:
                unmatched.append({"state": row.get("statename"), "county": row.get("countyname")})
                continue
            for fips, allocated_acres, geometry_part in work_items:
                measures["forest_service_owned_acres"][fips] += allocated_acres
                if grassland:
                    measures["national_grasslands_acres"][fips] += allocated_acres
                if geometry_part:
                    simplified = mapping(shape(geometry_part).simplify(0.0005, preserve_topology=True))
                    base_feature = {
                        "type": "Feature", "id": str(feature.get("id") or fips),
                        "properties": {"county_fips": fips, "state_fips": state,
                                       "name": str(row.get("nfslandunitname") or "Forest Service land"),
                                       "land_unit_type": str(row.get("nfslandunittype") or ""), "acres": round(allocated_acres)},
                        "geometry": simplified
                    }
                    ids = ("forest_service_owned_acres", "national_grasslands_acres") if grassland else ("forest_service_owned_acres",)
                    for measure_id in ids:
                        key = (measure_id, fips)
                        if key in polygon_handles:
                            polygon_handles.move_to_end(key)
                        else:
                            if len(polygon_handles) >= 64:
                                _, old_handle = polygon_handles.popitem(last=False)
                                old_handle.close()
                            path = polygon_root / measure_id / f"{fips}.jsonl"
                            polygon_handles[key] = path.open("a", encoding="utf-8", newline="\n")
                        polygon_handles[key].write(json.dumps(base_feature, separators=(",", ":"), ensure_ascii=False) + "\n")
                    geometry_rows += 1
            if source_rows % 10000 == 0:
                print(f"Processed {source_rows:,} cached Forest Service features.", file=sys.stderr, flush=True)
    finally:
        for handle in polygon_handles.values():
            handle.close()
    for measure_id, county_values in measures.items():
        rounded_counties = {code: round(value) for code, value in county_values.items()}
        rounded_states = Counter()
        for code, value in rounded_counties.items():
            rounded_states[code[:2]] += value
        write(OUT / f"{measure_id}_county_counts.json", [
            {"county_fips": code, "measure_value": value} for code, value in sorted(rounded_counties.items())
        ])
        write(OUT / f"{measure_id}_state_counts.json", [
            {"state_fips": code, "measure_value": value} for code, value in sorted(rounded_states.items())
        ])
    qa = {
        "source_url": SERVICE, "retrieved_at_utc": datetime.now(timezone.utc).isoformat(),
        "cache_status": cache_status, "source_rows_owned": source_rows, "geometry_rows": geometry_rows,
        "source_sha256": digest,
        "matched_counties": len({code for values in measures.values() for code in values}),
        "unmatched_rows": unmatched,
        "definitions": {
            "forest_service_owned_acres": "USDA FOREST SERVICE owner classification, all NFS land unit types",
            "national_grasslands_acres": "USDA FOREST SERVICE owner classification and NFS land unit type containing grassland"
        },
        "area_unit": "acres (GIS_ACRES summed then rounded to nearest whole acre)",
        "polygon_simplification": "Shapely simplify tolerance 0.0005 degrees with topology preservation; source features are already segmented by county",
        "geography": "State and county names mapped to 2026 Census TIGER county FIPS"
    }
    write(OUT / "qa_summary.json", qa)
    write(OUT / "manifest.json", {"source_sha256": digest, "generated_at_utc": qa["retrieved_at_utc"], "outputs": sorted(path.name for path in OUT.glob("*.json"))})
    if unmatched:
        print(f"Warning: {len(unmatched)} source rows could not be assigned to TIGER county FIPS.", file=sys.stderr)
    print(f"Built Forest Service acreage outputs from {source_rows:,} source rows and {geometry_rows:,} polygon geometries.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
