#!/usr/bin/env python3
"""Build current Forest Service owned and National Grasslands acreage totals."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import struct
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DATA = HERE / "data"
RAW = DATA / "raw"
OUT = DATA / "output"
SERVICE = "https://apps.fs.usda.gov/ArcX/rest/services/EDW/EDW_LandsAreaStatistics_01/MapServer/0/query"
USER_AGENT = "state-model-data-pipeline/0.1 (local research tool)"

STATE_FIPS = {
    "alabama":"01", "alaska":"02", "arizona":"04", "arkansas":"05", "california":"06", "colorado":"08", "connecticut":"09", "delaware":"10", "district of columbia":"11", "florida":"12", "georgia":"13", "hawaii":"15", "idaho":"16", "illinois":"17", "indiana":"18", "iowa":"19", "kansas":"20", "kentucky":"21", "louisiana":"22", "maine":"23", "maryland":"24", "massachusetts":"25", "michigan":"26", "minnesota":"27", "mississippi":"28", "missouri":"29", "montana":"30", "nebraska":"31", "nevada":"32", "new hampshire":"33", "new jersey":"34", "new mexico":"35", "new york":"36", "north carolina":"37", "north dakota":"38", "ohio":"39", "oklahoma":"40", "oregon":"41", "pennsylvania":"42", "rhode island":"44", "south carolina":"45", "south dakota":"46", "tennessee":"47", "texas":"48", "utah":"49", "vermont":"50", "virginia":"51", "washington":"53", "west virginia":"54", "wisconsin":"55", "wyoming":"56", "puerto rico":"72", "guam":"66", "virgin islands":"78"
}


def norm(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    value = value.casefold().replace("&", " and ")
    value = re.sub(r"[^a-z0-9]+", " ", value)
    value = re.sub(r"\b(county|parish|borough|census area|municipio|city and borough)\b", " ", value)
    return " ".join(value.split())


def dbf_rows(path: Path):
    """Read just the character fields needed from the local TIGER DBF."""
    with path.open("rb") as handle:
        header = handle.read(32)
        if len(header) != 32:
            raise RuntimeError(f"Invalid TIGER DBF: {path}")
        row_count = struct.unpack("<I", header[4:8])[0]
        header_len = struct.unpack("<H", header[8:10])[0]
        row_len = struct.unpack("<H", header[10:12])[0]
        fields = []
        while handle.tell() < header_len - 1:
            block = handle.read(32)
            if not block or block[0] == 0x0D:
                break
            name = block[:11].split(b"\0", 1)[0].decode("ascii")
            fields.append((name, block[11], block[16]))
        offsets = {}
        cursor = 1
        for name, _kind, width in fields:
            offsets[name] = (cursor, width)
            cursor += width
        for _ in range(row_count):
            record = handle.read(row_len)
            if not record or record[:1] == b"*":
                continue
            values = {}
            for name in ("STATEFP", "COUNTYFP", "NAME"):
                start, width = offsets[name]
                values[name] = record[start:start+width].decode("latin-1").strip()
            yield values


def county_lookup(path: Path) -> dict[tuple[str, str], str]:
    lookup: dict[tuple[str, str], str] = {}
    for row in dbf_rows(path):
        state = row["STATEFP"].zfill(2)
        fips = state + row["COUNTYFP"].zfill(3)
        lookup[(state, norm(row["NAME"]))] = fips
    return lookup


def fetch(refresh: bool) -> tuple[list[dict], str, str]:
    RAW.mkdir(parents=True, exist_ok=True)
    cache = RAW / "forest_service_acreage_features.json"
    fresh = cache.exists() and datetime.now(timezone.utc) - datetime.fromtimestamp(cache.stat().st_mtime, timezone.utc) < timedelta(days=365)
    if fresh and not refresh:
        body = cache.read_bytes()
        return json.loads(body), hashlib.sha256(body).hexdigest(), "cache"
    rows: list[dict] = []
    offset = 0
    while True:
        params = {
            "f": "geojson", "where": "ownerclassification = 'USDA FOREST SERVICE'",
            "outFields": "gis_acres,nfslandunittype,nfslandunitname,countyname,statename,ownerclassification",
            "returnGeometry": "true", "outSR": "4326", "resultRecordCount": "2000", "resultOffset": str(offset),
            "orderByFields": "objectid"
        }
        request = urllib.request.Request(SERVICE + "?" + urllib.parse.urlencode(params), headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=180) as response:
            payload = json.load(response)
        if payload.get("error"):
            raise RuntimeError(f"Forest Service query error: {payload['error']}")
        features = payload.get("features", [])
        rows.extend(features)
        if not features or len(features) < 2000:
            break
        offset += len(features)
    body = (json.dumps(rows, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    cache.write_bytes(body)
    return rows, hashlib.sha256(body).hexdigest(), "download"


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
    lookup = county_lookup(county_dbf)
    rows, digest, cache_status = fetch(args.refresh)
    try:
        from shapely.geometry import mapping, shape
    except ImportError as exc:
        raise RuntimeError("Forest Service polygon processing requires Shapely; install the project's EPA pipeline requirements.") from exc
    measures = {"forest_service_owned_acres": Counter(), "national_grasslands_acres": Counter()}
    state_totals = {key: Counter() for key in measures}
    polygon_features = {key: {} for key in measures}
    unmatched = []
    for feature in rows:
        row = feature.get("properties", {})
        geometry = feature.get("geometry")
        state = STATE_FIPS.get(norm(str(row.get("statename") or "")))
        county = norm(str(row.get("countyname") or ""))
        fips = lookup.get((state, county)) if state else None
        acres = row.get("gis_acres")
        if not fips or acres is None:
            unmatched.append({"state": row.get("statename"), "county": row.get("countyname")})
            continue
        value = float(acres)
        measures["forest_service_owned_acres"][fips] += value
        state_totals["forest_service_owned_acres"][state] += value
        if geometry:
            polygon = shape(geometry).simplify(0.0005, preserve_topology=True)
            polygon_features["forest_service_owned_acres"].setdefault(fips, []).append({
                "type": "Feature", "id": str(feature.get("id") or fips),
                "properties": {"county_fips": fips, "state_fips": state,
                               "name": str(row.get("nfslandunitname") or "Forest Service land"),
                               "land_unit_type": str(row.get("nfslandunittype") or ""), "acres": round(value)},
                "geometry": mapping(polygon)
            })
        if "grassland" in norm(str(row.get("nfslandunittype") or "")):
            measures["national_grasslands_acres"][fips] += value
            state_totals["national_grasslands_acres"][state] += value
            if geometry:
                polygon = shape(geometry).simplify(0.0005, preserve_topology=True)
                polygon_features["national_grasslands_acres"].setdefault(fips, []).append({
                    "type": "Feature", "id": str(feature.get("id") or fips),
                    "properties": {"county_fips": fips, "state_fips": state,
                                   "name": str(row.get("nfslandunitname") or "National Grassland"),
                                   "land_unit_type": str(row.get("nfslandunittype") or ""), "acres": round(value)},
                    "geometry": mapping(polygon)
                })
    OUT.mkdir(parents=True, exist_ok=True)
    for measure_id, county_values in measures.items():
        write(OUT / f"{measure_id}_county_counts.json", [
            {"county_fips": code, "measure_value": round(value)} for code, value in sorted(county_values.items())
        ])
        write(OUT / f"{measure_id}_state_counts.json", [
            {"state_fips": code, "measure_value": round(value)} for code, value in sorted(state_totals[measure_id].items())
        ])
        write(OUT / f"{measure_id}_county_polygons.json", {
            "type": "FeatureCollection",
            "features": [feature for code in sorted(polygon_features[measure_id])
                         for feature in polygon_features[measure_id][code]]
        })
    qa = {
        "source_url": SERVICE, "retrieved_at_utc": datetime.now(timezone.utc).isoformat(),
        "cache_status": cache_status, "source_rows_owned": len(rows), "source_sha256": digest,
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
    print(f"Built Forest Service acreage outputs from {len(rows)} source rows.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
