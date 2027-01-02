#!/usr/bin/env python3
"""Export compact static-site data from the local EPA pipeline outputs.

Run after the relevant pipeline scripts. Only app-ready values and the small
location fields used by the maps are written to web/data; pipeline inputs and
working files remain under ignored data-pipeline/**/data directories.
"""

from __future__ import annotations

import csv
import json
import shutil
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
PIPE = ROOT / "data-pipeline"
WEB_DATA = ROOT / "web" / "data"
DATA_YEAR_LIMIT = 10


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, separators=(",", ":"), ensure_ascii=False)
        handle.write("\n")


def read_count_rows(path: Path, geo_key: str, year: int | None = None) -> Counter[str]:
    rows = read_json(path, [])
    result: Counter[str] = Counter()
    for row in rows:
        if year is not None and int(row.get("measure_year", -1)) != year:
            continue
        code = row.get(geo_key)
        if code:
            result[str(code)] += int(row.get("measure_value", 0))
    return result


def add_rows(target: list[dict[str, Any]], measure_id: str, values: Counter[str]) -> None:
    target.extend({"measure_id": measure_id, "geo_id": geo, "value": value}
                  for geo, value in sorted(values.items()))


def read_locations() -> dict[str, dict[str, Any]]:
    base = PIPE / "EPA ECHO Facilities" / "data" / "output" / "locations"
    locations: dict[str, dict[str, Any]] = {}
    for path in sorted(base.glob("*.json")):
        for row in read_json(path, []):
            source_id = str(row.get("source_id", ""))
            if source_id and row.get("latitude") is not None and row.get("longitude") is not None:
                locations[source_id] = {
                    "id": source_id,
                    "name": row.get("facility_name") or "EPA facility",
                    "state": str(row.get("state_fips", "")),
                    "county": str(row.get("county_fips", "")),
                    "lat": row["latitude"],
                    "lon": row["longitude"],
                }
    return locations


def read_measure_locations(measure_id: str) -> dict[str, dict[str, Any]]:
    """Read measure-specific location partitions written by its pipeline."""
    base = PIPE / "ECHO Effluent Violations" / "data" / "output" / "locations"
    locations: dict[str, dict[str, Any]] = {}
    for path in sorted(base.glob("*.json")):
        for row in read_json(path, []):
            source_id = str(row.get("source_id", ""))
            if source_id and row.get("latitude") is not None and row.get("longitude") is not None:
                locations[source_id] = {
                    "id": source_id,
                    "name": row.get("facility_name") or "EPA facility",
                    "state": str(row.get("state_fips", "")),
                    "county": str(row.get("county_fips", "")),
                    "lat": row["latitude"],
                    "lon": row["longitude"],
                }
    return locations


def build_boundaries() -> dict[str, Any]:
    """Clip simplified county shapes to the States project land outlines."""
    from shapely.geometry import shape, mapping
    from shapely.ops import unary_union

    shp = PIPE / "shared-data" / "geography" / "tiger" / "2026" / "shapefile" / "tl_2026_us_county.shp"
    if not shp.exists():
        raise FileNotFoundError(f"Census TIGER county shapefile is missing: {shp}")
    outline_path = WEB_DATA / "us-states.json"
    if not outline_path.exists():
        raise FileNotFoundError(f"State land outlines are missing: {outline_path}")
    outline_data = read_json(outline_path, {})
    land_by_state = {str(feature.get("id", "")).zfill(2): shape(feature["geometry"]).buffer(0)
                     for feature in outline_data.get("features", [])}
    county_features = []
    state_geometries: dict[str, list[Any]] = defaultdict(list)
    state_names: dict[str, str] = {}
    try:
        import shapefile
        reader = shapefile.Reader(str(shp))
        fields = [field[0] for field in reader.fields[1:]]
        records = ((dict(zip(fields, item.record)), item.shape.__geo_interface__)
                   for item in reader.iterShapeRecords())
    except ImportError:
        # QGIS/OSGeo Python installations expose the same TIGER shapes via GDAL.
        from osgeo import ogr
        source = ogr.Open(str(shp))
        if source is None:
            raise RuntimeError(f"Could not open Census TIGER shapefile: {shp}")
        layer = source.GetLayer(0)
        def ogr_records():
            for feature in layer:
                props = {key: feature.GetField(key) for key in ("STATEFP", "COUNTYFP", "NAME")}
                yield props, json.loads(feature.GetGeometryRef().ExportToJson())
        records = ogr_records()
    for props, geometry in records:
        state = str(props["STATEFP"]).zfill(2)
        county = state + str(props["COUNTYFP"]).zfill(3)
        raw_geom = shape(geometry)
        state_geometries[state].append(raw_geom)
        # TIGER county polygons include large water areas. Clip each county to
        # the States project's state outline so county fills partition the
        # visible state land and do not color offshore water.
        land = land_by_state.get(state)
        if land is not None:
            raw_geom = raw_geom.buffer(0).intersection(land)
        geom = raw_geom.simplify(0.004, preserve_topology=True)
        state_names[state] = state
        county_features.append({
            "type": "Feature", "id": county,
            "properties": {"NAME": str(props.get("NAME", "")), "STATEFP": state, "COUNTYFP": county[-3:]},
            "geometry": mapping(geom),
        })
    state_features = []
    for state, geometries in sorted(state_geometries.items()):
        merged = unary_union(geometries).simplify(0.004, preserve_topology=True)
        state_features.append({"type": "Feature", "id": state,
                               "properties": {"name": state_names[state], "STATEFP": state},
                               "geometry": mapping(merged)})
    return {
        "states": {"type": "FeatureCollection", "features": state_features},
        "counties": {"type": "FeatureCollection", "features": county_features},
        "source": "U.S. Census Bureau 2026 TIGER/Line Counties; simplified for web display",
    }


def read_id_file(path: Path, measure_ids: set[str] | None = None) -> set[str]:
    values = set()
    for row in read_json(path, []):
        if measure_ids is None or row.get("measure_id") in measure_ids:
            registry_id = row.get("registry_id") or row.get("source_id")
            if registry_id:
                values.add(str(registry_id))
    return values


def parse_measure_year(value: str) -> int | None:
    """Parse the date formats present in EPA measure event exports."""
    text = str(value or "").strip()
    for date_format in ("%Y-%m-%d", "%Y%m%d", "%m/%d/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, date_format).year
        except ValueError:
            continue
    return None


def main() -> int:
    current_year = datetime.now(timezone.utc).year
    first_included_year = current_year - DATA_YEAR_LIMIT + 1
    options_path = ROOT / "web" / "measure_options.csv"
    with options_path.open(encoding="utf-8-sig", newline="") as handle:
        options = list(csv.DictReader(handle))
    if not options or any(not row.get("measure_key") for row in options):
        raise ValueError("measure_options.csv needs at least one row with a measure_key")

    states: list[dict[str, Any]] = []
    counties: list[dict[str, Any]] = []
    state_years: list[dict[str, Any]] = []
    county_years: list[dict[str, Any]] = []
    sources = {
        "epa_echo_facilities": PIPE / "EPA ECHO Facilities" / "data" / "output",
        "echo_effluent_violations": PIPE / "ECHO Effluent Violations" / "data" / "output",
    }
    for measure_id, folder in sources.items():
        out = folder
        if measure_id == "epa_echo_facilities":
            add_rows(states, measure_id, read_count_rows(out / "state_counts.json", "state_fips"))
            add_rows(counties, measure_id, read_count_rows(out / "county_counts.json", "county_fips"))
        else:
            for path, geo_key, target in (
                (out / "state_counts_by_year.json", "state_fips", state_years),
                (out / "county_counts_by_year.json", "county_fips", county_years),
            ):
                for row in read_json(path, []):
                    year = int(row["measure_year"])
                    if first_included_year <= year <= current_year:
                        target.append({"measure_id": measure_id, "geo_id": str(row[geo_key]),
                                       "year": year, "value": int(row["measure_value"])})

    fsa = PIPE / "Farm Service Agency" / "data" / "output"
    for measure_id in (
        "fsa_planted_failed_acres", "fsa_prevented_acres", "fsa_forage_grazing_acres",
        "fsa_specialty_planted_failed_acres", "fsa_specialty_prevented_acres", "fsa_farm_count",
    ):
        for path, geo_key, target in (
            (fsa / f"{measure_id}_state_counts_by_year.json", "state_fips", state_years),
            (fsa / f"{measure_id}_county_counts_by_year.json", "county_fips", county_years),
        ):
            for row in read_json(path, []):
                year = int(row["measure_year"])
                if first_included_year <= year <= current_year:
                    target.append({"measure_id": measure_id, "geo_id": str(row[geo_key]),
                                   "year": year, "value": int(row["measure_value"])})

    ag_census = PIPE / "USDA 2022 Census of Agriculture" / "data" / "output"
    for measure_id in (
        "usda_2022_cattle_inventory", "usda_2022_hog_inventory", "usda_2022_sheep_inventory",
        "usda_2022_goat_inventory", "usda_2022_horse_inventory", "usda_2022_poultry_inventory",
        "usda_2022_animal_inventory",
    ):
        add_rows(states, measure_id, read_count_rows(ag_census / f"{measure_id}_state_counts.json", "state_fips"))
        add_rows(counties, measure_id, read_count_rows(ag_census / f"{measure_id}_county_counts.json", "county_fips"))

    forest_service = PIPE / "US Forest Service Acreage" / "data" / "output"
    for measure_id in ("forest_service_owned_acres", "national_grasslands_acres"):
        state_path = forest_service / f"{measure_id}_state_counts.json"
        county_path = forest_service / f"{measure_id}_county_counts.json"
        if not state_path.is_file() or not county_path.is_file():
            raise FileNotFoundError(
                "Forest Service acreage outputs are missing. Run "
                '"data-pipeline/US Forest Service Acreage/pipeline.py" before build_web_data.py.'
            )
        add_rows(states, measure_id, read_count_rows(state_path, "state_fips"))
        add_rows(counties, measure_id, read_count_rows(county_path, "county_fips"))

    rd_multifamily = PIPE / "USDA Rural Development Multifamily" / "data" / "output"
    rd_measure_ids = (
        "usda_rd_multifamily_units", "usda_rd_elderly_units", "usda_rd_section_515_units",
        "usda_rd_section_514_farm_labor_units", "usda_rd_revitalization_units", "usda_rd_tax_credit_units",
    )
    location_years: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    for measure_id in rd_measure_ids:
        for path, geo_key, target in (
            (rd_multifamily / f"{measure_id}_state_counts_by_year.json", "state_fips", state_years),
            (rd_multifamily / f"{measure_id}_county_counts_by_year.json", "county_fips", county_years),
        ):
            for row in read_json(path, []):
                year = int(row["measure_year"])
                if first_included_year <= year <= current_year:
                    target.append({"measure_id": measure_id, "geo_id": str(row[geo_key]),
                                   "year": year, "value": int(row["measure_value"])})
        for row in read_json(rd_multifamily / f"{measure_id}_locations.json", []):
            source_id = str(row.get("id", ""))
            if source_id and row.get("lat") is not None and row.get("lon") is not None:
                location_years[measure_id][source_id].update(int(year) for year in row.get("years", []))

    acs = PIPE / "Census" / "data" / "output"
    acs_meta = read_json(acs / "acs_estimates.metadata.json", {})
    latest_acs_year = int(acs_meta.get("latest_acs_year", current_year))
    first_acs_year = latest_acs_year - 9
    for path, geo_key, target in (
        (acs / "state_counts_by_year.json", "state_fips", state_years),
        (acs / "county_counts_by_year.json", "county_fips", county_years),
    ):
        for row in read_json(path, []):
            year = int(row["measure_year"])
            if first_acs_year <= year <= latest_acs_year:
                target.append({"measure_id": row["measure_id"], "geo_id": str(row[geo_key]),
                               "year": year, "value": int(row["measure_value"])})

    # Cumulative annual measures sum the window; slowly changing measures use
    # the latest available value for each geography in that window.
    measure_types = {row["measure_key"]: row.get("aggregation_type", "cumulative")
                     for row in options}
    aggregated_year_ids = {row["measure_id"] for row in state_years}
    for measure_id in aggregated_year_ids:
        for source, target in ((state_years, states), (county_years, counties)):
            totals: Counter[str] = Counter()
            latest: dict[str, tuple[int, int | float]] = {}
            for row in source:
                if row["measure_id"] == measure_id:
                    if measure_types.get(measure_id) == "slowly_changing":
                        previous = latest.get(row["geo_id"])
                        if previous is None or row["year"] > previous[0]:
                            latest[row["geo_id"]] = (row["year"], row["value"])
                    else:
                        totals[row["geo_id"]] += row["value"]
            if measure_types.get(measure_id) == "slowly_changing":
                add_rows(target, measure_id, Counter({geo: value for geo, (_, value) in latest.items()}))
            else:
                add_rows(target, measure_id, totals)

    air = PIPE / "ICIS Air Violations" / "data" / "output"
    locations = read_locations()
    air_ids = read_id_file(air / "facility_registry_ids.json", {"icis_air_violations_hpv", "icis_air_violations_frv"})
    air_state_year: dict[tuple[str, int], set[str]] = defaultdict(set)
    air_county_year: dict[tuple[str, int], set[str]] = defaultdict(set)
    air_location_years: dict[str, set[int]] = defaultdict(set)
    for row in read_json(air / "facility_registry_years.json", []):
        registry = str(row.get("registry_id", ""))
        loc = locations.get(registry)
        if loc:
            try:
                year = int(row["measure_year"])
            except (KeyError, TypeError, ValueError):
                continue
            if not first_included_year <= year <= current_year:
                continue
            air_state_year[(loc["state"], year)].add(registry)
            air_county_year[(loc["county"], year)].add(registry)
            air_location_years[registry].add(year)
    state_years.extend({"measure_id": "icis_air_violations", "geo_id": geo, "year": year, "value": len(ids)}
                       for (geo, year), ids in sorted(air_state_year.items()))
    county_years.extend({"measure_id": "icis_air_violations", "geo_id": geo, "year": year, "value": len(ids)}
                        for (geo, year), ids in sorted(air_county_year.items()))
    air_state_totals: Counter[str] = Counter()
    air_county_totals: Counter[str] = Counter()
    for registry, years in air_location_years.items():
        loc = locations[registry]
        air_state_totals[loc["state"]] += len(years)
        air_county_totals[loc["county"]] += len(years)
    add_rows(states, "icis_air_violations", air_state_totals)
    add_rows(counties, "icis_air_violations", air_county_totals)

    location_sets: dict[str, dict[str, float]] = {}
    location_sets["epa_echo_facilities"] = {key: 1 for key in locations}

    effluent_locations = read_measure_locations("echo_effluent_violations")
    locations.update(effluent_locations)
    effluent_ids: set[str] = set()
    effluent_path = PIPE / "ECHO Effluent Violations" / "data" / "output" / "e90_violations_by_facility.csv"
    if effluent_path.exists():
        with effluent_path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                registry = str(row.get("registry_id", ""))
                date = str(row.get("monitoring_period_end_date", ""))
                if registry:
                    effluent_ids.add(registry)
                    year = parse_measure_year(date)
                    if year is not None and first_included_year <= year <= current_year:
                        location_years["echo_effluent_violations"][registry].add(year)
    location_sets["echo_effluent_violations"] = {
        key: 1 for key in effluent_ids if location_years["echo_effluent_violations"].get(key)
    }

    for row in read_json(air / "facility_registry_years.json", []):
        measure_id = str(row.get("measure_id", ""))
        registry = str(row.get("registry_id", ""))
        if measure_id.startswith("icis_air_violations_") and registry:
            try:
                year = int(row["measure_year"])
                if first_included_year <= year <= current_year:
                    location_years["icis_air_violations"][registry].add(year)
            except (KeyError, TypeError, ValueError):
                pass
    location_sets["icis_air_violations"] = {key: 1 for key in air_location_years}
    location_years["icis_air_violations"] = air_location_years

    rsei_path = PIPE / "RSEI Weighted Facilities" / "data" / "output" / "rsei_weighted_facilities.csv"
    rsei_weights: Counter[str] = Counter()
    if rsei_path.exists():
        with rsei_path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                registry = row.get("REGISTRY_ID", "")
                if registry and row.get("RSEI_INHALATION_WEIGHT"):
                    rsei_weights[registry] += float(row["RSEI_INHALATION_WEIGHT"])
    location_sets["rsei_weighted_facilities"] = dict(rsei_weights)
    for measure_id in rd_measure_ids:
        location_sets[measure_id] = {}
        source_path = rd_multifamily / f"{measure_id}_locations.json"
        for row in read_json(source_path, []):
            source_id = str(row.get("id", ""))
            if not source_id or row.get("lat") is None or row.get("lon") is None:
                continue
            locations[source_id] = {"id": source_id, "name": row.get("name") or "USDA Rural Development project",
                                    "state": str(row.get("state", "")), "county": str(row.get("county", "")),
                                    "lat": row["lat"], "lon": row["lon"]}
            location_sets[measure_id][source_id] = float(row.get("value", 0))
            location_years[measure_id][source_id].update(int(year) for year in row.get("years", []))
    rsei_state: Counter[str] = Counter()
    rsei_county: Counter[str] = Counter()
    for registry, value in rsei_weights.items():
        loc = locations.get(registry)
        if loc:
            rsei_state[loc["state"]] += value
            rsei_county[loc["county"]] += value
    add_rows(states, "rsei_weighted_facilities", rsei_state)
    add_rows(counties, "rsei_weighted_facilities", rsei_county)

    location_chunks: dict[str, int] = {}
    for measure_id, measure_locations in location_sets.items():
        legacy = WEB_DATA / "locations" / f"{measure_id}.json"
        if legacy.exists():
            legacy.unlink()
        measure_dir = WEB_DATA / "locations" / measure_id
        if measure_dir.exists():
            shutil.rmtree(measure_dir)
        by_state: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for registry, value in measure_locations.items():
            loc = locations.get(registry)
            if loc:
                row = {**loc, "value": value}
                years = location_years.get(measure_id, {}).get(registry)
                if years:
                    row["years"] = sorted(years)
                by_state[loc["state"]].append(row)
        index: dict[str, list[str]] = {}
        chunk_count = 0
        for state, rows in sorted(by_state.items()):
            index[state] = []
            for offset in range(0, len(rows), 20_000):
                filename = f"{state}-{offset // 20_000:03d}.json"
                write_json(measure_dir / filename, rows[offset:offset + 20_000])
                index[state].append(filename)
                chunk_count += 1
        write_json(measure_dir / "index.json", index)
        location_chunks[measure_id] = chunk_count

    # Forest Service polygon measures are published as one simplified GeoJSON
    # FeatureCollection per county so the county page fetches only its shape.
    forest_output = PIPE / "US Forest Service Acreage" / "data" / "output" / "polygons"
    polygon_measure_ids = ("forest_service_owned_acres", "national_grasslands_acres")
    for measure_id in polygon_measure_ids:
        source_dir = forest_output / measure_id
        measure_dir = WEB_DATA / "locations" / measure_id
        if measure_dir.exists():
            shutil.rmtree(measure_dir)
        index: dict[str, dict[str, list[str]]] = defaultdict(dict)
        county_files = sorted(source_dir.glob("*.jsonl")) if source_dir.is_dir() else []
        for source_path in county_files:
            county = source_path.stem
            if len(county) != 5:
                continue
            chunk: list[dict[str, Any]] = []
            chunk_size = len('{"type":"FeatureCollection","features":[]}')
            files = []
            offset = 0
            with source_path.open(encoding="utf-8") as handle:
                for line in handle:
                    feature = json.loads(line)
                    feature_size = len(json.dumps(feature, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) + 1
                    if feature_size > 4 * 1024 * 1024:
                        raise ValueError(f"A simplified polygon exceeds 4 MB: {measure_id}/{county}")
                    if chunk and chunk_size + feature_size > 4 * 1024 * 1024:
                        filename = f"{county}-{offset:03}.json"
                        write_json(measure_dir / filename, {"type": "FeatureCollection", "features": chunk})
                        size = (measure_dir / filename).stat().st_size
                        if size >= 50 * 1024 * 1024:
                            raise ValueError(f"Polygon location file exceeds the 50 MB project limit: {measure_id}/{filename} ({size} bytes)")
                        files.append(filename)
                        offset += 1
                        chunk = []
                        chunk_size = len('{"type":"FeatureCollection","features":[]}')
                    chunk.append(feature)
                    chunk_size += feature_size
            if chunk:
                filename = f"{county}-{offset:03}.json"
                write_json(measure_dir / filename, {"type": "FeatureCollection", "features": chunk})
                size = (measure_dir / filename).stat().st_size
                if size >= 50 * 1024 * 1024:
                    raise ValueError(f"Polygon location file exceeds the 50 MB project limit: {measure_id}/{filename} ({size} bytes)")
                files.append(filename)
            if files:
                index[county[:2]][county] = files
        write_json(measure_dir / "index.json", index)
        location_chunks[measure_id] = sum(len(files) for county_map in index.values() for files in county_map.values())

    write_json(WEB_DATA / "states.json", states)
    write_json(WEB_DATA / "counties.json", counties)
    # ICIS Air yearly rows are added below the ACS/ECHO aggregation block, so
    # determine the final export set only after every annual measure is loaded.
    annual_ids = {row["measure_id"] for row in state_years}
    state_years = [row for row in state_years if row["measure_id"] in annual_ids]
    county_years = [row for row in county_years if row["measure_id"] in annual_ids]
    write_json(WEB_DATA / "state_years.json", state_years)
    write_json(WEB_DATA / "county_years.json", county_years)
    write_json(WEB_DATA / "boundaries.json", build_boundaries())
    write_json(WEB_DATA / "manifest.json", {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "location_rows": {key: sum(1 for registry in value if registry in locations) for key, value in location_sets.items()},
        "location_chunks": location_chunks,
        "yearly_measure_ids": sorted({row["measure_id"] for row in state_years}),
        "year_window": {"first_included_year": first_included_year, "last_included_year": current_year},
        "inputs": "Local outputs under data-pipeline/*/data/output",
    })
    print(f"Wrote compact web objects to {WEB_DATA}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
