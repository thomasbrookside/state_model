#!/usr/bin/env python3
"""Build annual USDA Rural Development multifamily housing unit measures."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
SOURCE = DATA / "source" / "mfhd_active_projects.csv"
OUT = DATA / "output"
SOURCE_URL = "https://www.sc.egov.usda.gov/data/files/MFH_Section_515/ActiveProjects/mfhd_active_projects.csv"
MEASURES = {
    "usda_rd_multifamily_units": lambda r: True,
    "usda_rd_elderly_units": lambda r: r["rental_code"].upper() in {"EL", "MX", "CG"},
    "usda_rd_section_515_units": lambda r: r["labor_housing_type"] == "0",
    "usda_rd_section_514_farm_labor_units": lambda r: r["labor_housing_type"] in {"1", "2"},
    "usda_rd_revitalization_units": lambda r: r["revitalization_indicator"] == "1",
    "usda_rd_tax_credit_units": lambda r: r["tax_credit_indicator"].upper() == "Y",
}
ALIASES = {
    "state_fips": ("state_fips", "state_code", "state"),
    "county_fips": ("county_fips", "county_code", "county"),
    "state_county_fips": ("state_county_fips_code", "state_county_fips"),
    "project_size": ("project_size",), "date_of_operation": ("date_of_operation",),
    "project_name": ("project_name",), "latitude": ("latitude", "lat"),
    "longitude": ("longitude", "lon", "long"), "rental_code": ("rental_code",),
    "labor_housing_type": ("labor_housing_type",),
    "revitalization_indicator": ("revitalization_indicator", "revitilization_indicator"),
    # Current USDA export labels the yes/no tax-credit status as Tax_Status_Indicator.
    "tax_credit_indicator": ("tax_credit_indicator", "tax_status_indicator"),
}


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def write_json(path: Path, value: object, pretty: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2 if pretty else None,
                               separators=None if pretty else (",", ":")) + "\n", encoding="utf-8")


def parse_date(raw: str) -> date | None:
    text = raw.strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def main() -> int:
    if not SOURCE.exists():
        SOURCE.parent.mkdir(parents=True, exist_ok=True)
        request = urllib.request.Request(SOURCE_URL, headers={"User-Agent": "state-model data pipeline"})
        with urllib.request.urlopen(request, timeout=180) as response, SOURCE.open("wb") as target:
            target.write(response.read())
    with SOURCE.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        headers = {name.strip().lower(): name for name in (reader.fieldnames or [])}
        columns = {}
        for key, options in ALIASES.items():
            column = next((headers[name] for name in options if name in headers), None)
            if column is None and key not in {"state_county_fips", "state_fips", "county_fips"}:
                raise RuntimeError(f"Required source column missing: {key}; available: {reader.fieldnames}")
            columns[key] = column
        if not columns["state_county_fips"] and not (columns["state_fips"] and columns["county_fips"]):
            raise RuntimeError(f"Required source FIPS columns missing; available: {reader.fieldnames}")
        records = []
        for source_row, row in enumerate(reader, start=2):
            item = {key: (row.get(col) or "").strip() if col else "" for key, col in columns.items()}
            if item["state_county_fips"]:
                combined = re.sub(r"\D", "", item["state_county_fips"]).zfill(5)
                item["state_fips"], item["county_fips"] = combined[:2], combined[2:]
            state = re.sub(r"\D", "", item["state_fips"]).zfill(2)
            county_raw = re.sub(r"\D", "", item["county_fips"])
            county = county_raw.zfill(3)[-3:]
            try:
                units = int(float(item["project_size"].replace(",", "")))
            except (ValueError, AttributeError):
                units = -1
            op_date = parse_date(item["date_of_operation"])
            lat = lon = None
            try:
                lat, lon = float(item["latitude"]), float(item["longitude"])
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    lat = lon = None
            except ValueError:
                pass
            if not re.fullmatch(r"\d{2}", state) or state == "00" or not re.fullmatch(r"\d{3}", county) or county in {"000", "998"}:
                continue
            item.update(state_fips=state, county_fips=state + county, units=units, op_date=op_date,
                        latitude=lat, longitude=lon, source_row=source_row)
            records.append(item)

    current_year = datetime.now(timezone.utc).year
    years = list(range(current_year - 9, current_year + 1))
    state_year: dict[str, Counter[str]] = {m: Counter() for m in MEASURES}
    county_year: dict[str, Counter[str]] = {m: Counter() for m in MEASURES}
    locs: dict[str, dict[str, dict[str, object]]] = {m: {} for m in MEASURES}
    invalid_units = missing_date = missing_coordinates = 0
    for row in records:
        if row["units"] < 0:
            invalid_units += 1
            continue
        if row["op_date"] is None:
            missing_date += 1
            continue
        # A project starts in the first year for which January 1 is on/after its operation date.
        start_year = row["op_date"].year if row["op_date"] == date(row["op_date"].year, 1, 1) else row["op_date"].year + (1 if row["op_date"].month > 1 or row["op_date"].day > 1 else 0)
        for measure_id, predicate in MEASURES.items():
            if not predicate(row):
                continue
            source_id = f"{row['state_fips']}-{row['source_row']}"
            locs[measure_id][source_id] = {
                "id": source_id,
                "name": f"{row['project_name'] or 'Unnamed USDA Rural Development project'} - {row['units']} Units",
                "state": row["state_fips"], "county": row["county_fips"],
                "lat": row["latitude"], "lon": row["longitude"], "value": row["units"],
                "years": [year for year in years if year >= start_year],
            }
            if row["latitude"] is None:
                missing_coordinates += 1
            for year in years:
                if year >= start_year:
                    state_year[measure_id][(row["state_fips"], year)] += row["units"]
                    county_year[measure_id][(row["county_fips"], year)] += row["units"]

    OUT.mkdir(parents=True, exist_ok=True)
    outputs = []
    qa_measures = {}
    for measure_id in MEASURES:
        state_rows = [{"measure_id": measure_id, "state_fips": geo, "measure_year": year, "measure_value": value}
                      for (geo, year), value in sorted(state_year[measure_id].items())]
        county_rows = [{"measure_id": measure_id, "county_fips": geo, "measure_year": year, "measure_value": value}
                       for (geo, year), value in sorted(county_year[measure_id].items())]
        locations = [row for row in locs[measure_id].values() if row["lat"] is not None and row["lon"] is not None and row["years"]]
        for fname, payload in ((f"{measure_id}_state_counts_by_year.json", state_rows),
                               (f"{measure_id}_county_counts_by_year.json", county_rows),
                               (f"{measure_id}_locations.json", locations)):
            write_json(OUT / fname, payload)
            outputs.append(fname)
        qa_measures[measure_id] = {"property_rows": len(locs[measure_id]), "located_properties": len(locations),
                                   "state_year_rows": len(state_rows), "county_year_rows": len(county_rows)}
    write_json(OUT / "qa_summary.json", {"generated_at_utc": now(), "source_url": SOURCE_URL,
        "source_sha256": hashlib.sha256(SOURCE.read_bytes()).hexdigest(), "source_rows_with_valid_fips": len(records),
        "invalid_project_size_rows_excluded": invalid_units, "missing_operation_date_rows_excluded": missing_date,
        "property_rows_missing_coordinates": missing_coordinates,
        "year_window": {"first": years[0], "last": years[-1]},
        "date_rule": "A project counts in year Y when Date_Of_Operation <= January 1 of Y.",
        "unit": "Project_Size", "geography": "Source state/county FIPS; invalid and non-county FIPS excluded.",
        "measures": qa_measures}, pretty=True)
    write_json(OUT / "manifest.json", {"generated_at_utc": now(), "source_url": SOURCE_URL,
        "aggregation_type": "slowly_changing", "outputs": outputs + ["qa_summary.json"],
        "measure_ids": list(MEASURES), "year_window": years}, pretty=True)
    print(f"Built six USDA Rural Development measures for {years[0]}–{years[-1]}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
