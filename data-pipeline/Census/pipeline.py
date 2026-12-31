#!/usr/bin/env python3
"""Fetch ACS subject-table 5-year estimates for states and counties."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
OUT = HERE / "data" / "output"
API = "https://api.census.gov/data"
CENSUS_API_KEY = os.environ.get("CENSUS_API_KEY", "").strip()
CACHE_VERSION = 2


def get_json(url: str) -> list[list[str]]:
    request = urllib.request.Request(url, headers={"User-Agent": "state-model-data-pipeline/0.1"})
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                body = response.read().decode("utf-8-sig").strip()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            preview = " ".join(detail[:240].split())
            last_error = ValueError(f"HTTP {exc.code}: {preview or exc.reason}")
            if exc.code < 500:
                break
            if attempt < 2:
                time.sleep(attempt + 1)
            continue
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(2 ** attempt)
            continue
        try:
            if not body:
                raise ValueError("Census API returned an empty response")
            try:
                payload = json.loads(body)
            except json.JSONDecodeError as exc:
                preview = " ".join(body[:240].split())
                raise ValueError(f"Census API returned non-JSON data: {preview!r}") from exc
            if not isinstance(payload, list):
                raise ValueError(f"Census API returned unexpected data: {str(payload)[:240]}")
            return payload
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(attempt + 1)
    parts = urllib.parse.urlsplit(url)
    safe_query = urllib.parse.urlencode([(key, value) for key, value in urllib.parse.parse_qsl(parts.query)
                                         if key.casefold() != "key"])
    safe_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, safe_query, parts.fragment))
    raise RuntimeError(f"Census API request failed after 3 attempts ({safe_url}): {last_error}")


def fetch(year: int, variables: list[str], geography: str) -> list[dict[str, str]]:
    params = {"get": ",".join(["NAME", *variables]), "for": geography, "key": CENSUS_API_KEY}
    if geography == "county:*":
        params["in"] = "state:*"
    url = f"{API}/{year}/{CONFIG['dataset']}?{urllib.parse.urlencode(params)}"
    rows = get_json(url)
    if not rows:
        return []
    return [dict(zip(rows[0], row)) for row in rows[1:]]


def write(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true", help="force fresh API requests")
    args = parser.parse_args()
    if not CENSUS_API_KEY:
        raise RuntimeError(
            "A Census API key is required. Request a free key at "
            "https://api.census.gov/data/key_signup.html, then set the CENSUS_API_KEY "
            "environment variable before running this pipeline."
        )
    cache = OUT / "acs_estimates.json"
    metadata = OUT / "acs_estimates.metadata.json"
    if cache.exists() and metadata.exists() and not args.refresh:
        try:
            stamp = datetime.fromisoformat(json.loads(metadata.read_text(encoding="utf-8"))["fetched_at_utc"])
            if (datetime.now(timezone.utc) - stamp).days <= CONFIG["cache_max_age_days"] and json.loads(metadata.read_text(encoding="utf-8")).get("pipeline_version") == CACHE_VERSION:
                data = json.loads(cache.read_text(encoding="utf-8"))
                for name in ("state", "county"):
                    write(OUT / f"{name}_counts_by_year.json", data[name])
                print(f"Using cached ACS data ({metadata.name})")
                return 0
        except (OSError, KeyError, ValueError, json.JSONDecodeError):
            pass

    variables = CONFIG["variables"]
    tables: dict[str, list[dict[str, str]]] = defaultdict(list)
    for item in variables:
        table = item["expression"].split("_")[0] + "_" + item["expression"].split("_")[1]
        tables[table].append(item)
    current = datetime.now(timezone.utc).year
    # ACS 5-year releases trail the calendar year. Probe backwards for the
    # most recent published year, then retain that year and its prior nine.
    latest = None
    for year in range(current, current - 5, -1):
        try:
            fetch(year, ["S0101_C01_001E"], "state:*")
            latest = year
            break
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, RuntimeError):
            continue
    if latest is None:
        raise RuntimeError("Could not find a currently available ACS 5-year release")

    state_rows: list[dict[str, Any]] = []
    county_rows: list[dict[str, Any]] = []
    for year in range(latest - 9, latest + 1):
        print(f"Fetching ACS {year} subject estimates...")
        state_data: dict[str, dict[str, str]] = {}
        county_data: dict[str, dict[str, str]] = {}
        for table, items in tables.items():
            fields = sorted({field for item in items
                             for expression in (item["expression"], item.get("denominator_expression", ""))
                             for field in expression.split("+") if field})
            for geo, target, code_key in (("state:*", state_data, "state"), ("county:*", county_data, "county")):
                for attempt in range(3):
                    try:
                        for row in fetch(year, fields, geo):
                            geo_id = row["state"] if code_key == "state" else row["state"] + row["county"]
                            target.setdefault(geo_id, {}).update(row)
                        break
                    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, RuntimeError) as exc:
                        if "HTTP 400" in str(exc):
                            # Subject-table variables can be revised over time.
                            # Retry each requested measure separately and retain
                            # available measures when an older vintage omits one.
                            for item in items:
                                item_fields = item["expression"].split("+")
                                if item.get("denominator_expression"):
                                    item_fields.extend(item["denominator_expression"].split("+"))
                                try:
                                    for row in fetch(year, item_fields, geo):
                                        geo_id = row["state"] if code_key == "state" else row["state"] + row["county"]
                                        target.setdefault(geo_id, {}).update(row)
                                except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, RuntimeError) as item_error:
                                    if "HTTP 400" not in str(item_error):
                                        raise
                                    print(f"  Skipping unavailable {item['expression']} for {year} ({geo}): {item_error}")
                            break
                        if attempt == 2:
                            raise RuntimeError(f"ACS request failed for {year} {table} {geo}: {exc}") from exc
                        time.sleep(attempt + 1)
        for item in variables:
            fields = item["expression"].split("+")
            for target, source, geo_key in ((state_rows, state_data, "state_fips"), (county_rows, county_data, "county_fips")):
                for geo, row in source.items():
                    values = [row.get(field, "") for field in fields]
                    denominator_expression = item.get("denominator_expression", "")
                    denominator_values = [row.get(field, "") for field in denominator_expression.split("+")] if denominator_expression else []
                    if any(not value or value == "-" for value in values + denominator_values):
                        continue
                    estimate = sum(float(value) for value in values)
                    if item.get("is_percent"):
                        denominator = sum(float(value) for value in denominator_values)
                        estimate = estimate * denominator / 100
                    target.append({"measure_id": item["id"], geo_key: geo, "measure_year": year,
                                   "measure_value": round(estimate)})
    payload = {"state": state_rows, "county": county_rows}
    write(cache, state_rows + county_rows)
    # Store the two scopes in the cache so a later cache hit can reconstruct outputs.
    temp = cache.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, cache)
    write(OUT / "state_counts_by_year.json", state_rows)
    write(OUT / "county_counts_by_year.json", county_rows)
    write(metadata, {"latest_acs_year": latest, "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
                     "pipeline_version": CACHE_VERSION})
    print(f"Wrote ACS years {latest - 9}–{latest}: {len(state_rows)} state and {len(county_rows)} county rows")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ACS pipeline failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
