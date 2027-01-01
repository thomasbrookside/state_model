#!/usr/bin/env python3
"""Aggregate USDA FSA annual crop acreage and farm counts by county and state."""

from __future__ import annotations

import argparse
import hashlib
import html.parser
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from io import BytesIO
from collections import defaultdict
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
DATA = HERE / "data"
RAW = DATA / "raw"
OUT = DATA / "output"
USER_AGENT = "state-model-data-pipeline/0.1 (local research tool)"

# USDA AMS examples from the linked definition, grouped by crop strings likely
# to appear in the FSA crop field. Category terms cover documented families.
SPECIALTY_CROPS = {
    "almond", "apple", "apricot", "aronia", "avocado", "banana", "blackberry", "blueberry",
    "breadfruit", "cacao", "cashew", "cherimoya", "chestnut", "citrus", "coconut", "coffee",
    "cranberry", "currant", "date", "feijoa", "fig", "filbert", "hazelnut", "gooseberry",
    "grape", "guava", "kiwi", "litchi", "macadamia", "mango", "nectarine", "olive", "papaya",
    "passion fruit", "peach", "pear", "pecan", "persimmon", "pineapple", "pistachio", "plum",
    "prune", "pomegranate", "quince", "raspberry", "strawberry", "walnut", "vegetable", "fruit",
    "tree nut", "almond", "artichoke", "asparagus", "bean", "beet", "broccoli", "brussels",
    "cabbage", "carrot", "cauliflower", "celeriac", "celery", "chickpea", "chive", "collard",
    "kale", "cucumber", "edamame", "eggplant", "endive", "garlic", "horseradish", "kohlrabi",
    "leek", "lentil", "lettuce", "melon", "mushroom", "mustard green", "okra", "onion", "parsley",
    "parsnip", "pea", "pepper", "potato", "pumpkin", "radish", "rhubarb", "rutabaga", "salsify",
    "spinach", "squash", "sweet corn", "sweet potato", "swiss chard", "taro", "tomato", "turnip",
    "watermelon", "herb", "spice", "basil", "mint", "oregano", "rosemary", "thyme", "ginger",
    "lavender", "hops", "nursery", "floriculture", "ornamental", "christmas tree", "cut flower",
}


class FsaLinks(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.casefold() == "a":
            values = dict(attrs)
            self._href = values.get("href") or ""
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() == "a" and self._href is not None:
            if self._href:
                self.links.append((self._href, " ".join(self._text).strip()))
            self._href = None
            self._text = []


def discover_year_urls(config: dict[str, Any]) -> dict[str, str]:
    """Resolve January release links from the official index at run time."""
    request = urllib.request.Request(config["source_page"], headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=int(config["http_timeout_seconds"])) as response:
        page = response.read().decode("utf-8", errors="replace")
    parser = FsaLinks()
    parser.feed(page)
    found: dict[str, str] = {}
    for year in range(int(config["first_crop_year"]), int(config["last_crop_year"]) + 1):
        matching = [(href, label) for href, label in parser.links
                    if re.search(rf"\b{year}\s+acreage data as of\b", label, re.I)]
        if not matching:
            continue
        january = [(href, label) for href, label in matching if re.search(r"\bjan(?:uary)?\b", label, re.I)]
        # Use the last release listed when a January final is not available.
        href, _ = (january or matching)[-1]
        release_url = urllib.parse.urljoin(config["source_page"], href)
        if not re.search(r"\.zip(?:$|\?)", release_url, re.I):
            request = urllib.request.Request(release_url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=int(config["http_timeout_seconds"])) as response:
                document = response.read().decode("utf-8", errors="replace")
            download_parser = FsaLinks()
            download_parser.feed(document)
            zip_links = [link for link, _ in download_parser.links if re.search(r"\.zip(?:$|\?)", link, re.I)]
            if not zip_links:
                zip_links = re.findall(r"https?[^\"'<> ]+\.zip(?:\?[^\"'<> ]*)?", document, re.I)
            if not zip_links:
                raise RuntimeError(f"Could not find the downloadable ZIP on FSA release page {release_url}")
            release_url = urllib.parse.urljoin(release_url, zip_links[-1])
        found[str(year)] = release_url
    return found


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def download(url: str, dest: Path, refresh: bool, max_age: int, timeout: int, chunk_size: int) -> dict[str, Any]:
    meta_path = dest.with_suffix(".metadata.json")
    if dest.exists() and meta_path.exists() and not refresh:
        meta = read_json(meta_path, {})
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(meta["downloaded_at_utc"]).astimezone(timezone.utc)).days
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if age <= max_age and meta.get("source_url") == url and meta.get("sha256") == digest and zipfile.is_zipfile(dest):
            return {"source_url": url, "sha256": digest, "retrieved_at_utc": meta["downloaded_at_utc"], "cache_status": "cache"}
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    error: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response, tmp.open("wb") as out:
                while block := response.read(chunk_size):
                    out.write(block)
            if not zipfile.is_zipfile(tmp):
                raise ValueError("response was not a ZIP file")
            digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
            os.replace(tmp, dest)
            retrieved = now()
            write_json(meta_path, {"source_url": url, "sha256": digest, "downloaded_at_utc": retrieved})
            return {"source_url": url, "sha256": digest, "retrieved_at_utc": retrieved, "cache_status": "download"}
        except (OSError, urllib.error.URLError, ValueError) as exc:
            error = exc
            tmp.unlink(missing_ok=True)
            if attempt < 2:
                time.sleep(attempt + 1)
    raise RuntimeError(f"Could not download {url}: {error}")


def norm_header(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def field(row: dict[str, str], *names: str) -> str:
    by_normalized = {norm_header(key): (value or "").strip() for key, value in row.items()}
    for name in names:
        if norm_header(name) in by_normalized:
            return by_normalized[norm_header(name)]
    return ""


def integer(value: str) -> int:
    text = value.strip().replace(",", "")
    if not text:
        return 0
    try:
        return int(float(text))
    except ValueError:
        return 0


def is_specialty(crop: str) -> bool:
    name = re.sub(r"[^a-z0-9 ]+", " ", crop.casefold())
    name = " ".join(name.split())
    if any(x in name for x in ("grain", "forage", "hay", "silage", "cotton", "soybean", "corn", "wheat", "rice", "sugar beet", "sugarcane", "peanut", "canola")):
        return False
    return any(term in name for term in SPECIALTY_CROPS)


def col_number(cell_ref: str) -> int:
    letters = re.match(r"[A-Z]+", cell_ref.upper())
    if not letters:
        return 0
    number = 0
    for char in letters.group(0):
        number = number * 26 + ord(char) - 64
    return number - 1


def worksheet_rows(workbook: zipfile.ZipFile, sheet_path: str):
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    strings: list[str] = []
    if "xl/sharedStrings.xml" in workbook.namelist():
        with workbook.open("xl/sharedStrings.xml") as source:
            for _, element in ET.iterparse(source, events=("end",)):
                if element.tag == f"{{{ns['m']}}}si":
                    strings.append("".join(t.text or "" for t in element.iter(f"{{{ns['m']}}}t")))
                    element.clear()
    with workbook.open(sheet_path) as source:
        row_values: list[str] | None = None
        for event, element in ET.iterparse(source, events=("start", "end")):
            if event == "start" and element.tag == f"{{{ns['m']}}}row":
                row_values = []
            elif event == "end" and element.tag == f"{{{ns['m']}}}c" and row_values is not None:
                index = col_number(element.attrib.get("r", ""))
                while len(row_values) <= index:
                    row_values.append("")
                cell_type = element.attrib.get("t", "")
                value_node = element.find("m:v", ns)
                if cell_type == "inlineStr":
                    value = "".join(t.text or "" for t in element.iter(f"{{{ns['m']}}}t"))
                elif value_node is None or value_node.text is None:
                    value = ""
                elif cell_type == "s":
                    value = strings[int(value_node.text)]
                else:
                    value = value_node.text
                row_values[index] = value
                element.clear()
            elif event == "end" and element.tag == f"{{{ns['m']}}}row" and row_values is not None:
                yield row_values
                row_values = None
                element.clear()


def workbook_sheet(archive: zipfile.ZipFile, sheet_name: str):
    workbooks = [name for name in archive.namelist() if name.lower().endswith(".xlsx")]
    if len(workbooks) != 1:
        raise RuntimeError(f"Expected one Excel workbook in FSA archive, found {workbooks}")
    with zipfile.ZipFile(BytesIO(archive.read(workbooks[0]))) as workbook:
        ns = {
            "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
            "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
            "p": "http://schemas.openxmlformats.org/package/2006/relationships",
        }
        root = ET.fromstring(workbook.read("xl/workbook.xml"))
        rel_root = ET.fromstring(workbook.read("xl/_rels/workbook.xml.rels"))
        relations = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rel_root.findall("p:Relationship", ns)}
        sheet_path = None
        for sheet in root.findall("m:sheets/m:sheet", ns):
            if sheet.attrib.get("name", "").casefold() == sheet_name.casefold():
                target = relations[sheet.attrib[f"{{{ns['r']}}}id"]]
                sheet_path = target.lstrip("/") if target.startswith("/") else "xl/" + target
                break
        if sheet_path is None:
            raise RuntimeError(f"Excel workbook is missing the {sheet_name} tab")
        rows = iter(worksheet_rows(workbook, sheet_path))
        headers = None
        buffered: list[list[str]] = []
        for candidate in rows:
            buffered.append(candidate)
            normalized = {norm_header(str(value)) for value in candidate}
            has_state = any(value in {"state", "statecode", "statefips", "statefp", "statefipscode"}
                            or (value.startswith("state") and ("code" in value or "fips" in value or value.endswith("fp")))
                            for value in normalized)
            has_county = any(value in {"county", "countycode", "countyfips", "countyfp", "countyfipscode"}
                             or (value.startswith("county") and ("code" in value or "fips" in value or value.endswith("fp")))
                             for value in normalized)
            if has_state and has_county:
                headers = candidate
                break
            if len(buffered) >= 30:
                break
        if headers is None:
            raise RuntimeError(f"Could not find a state and county header row in Excel {sheet_name} tab")
        names = [str(value).strip() for value in headers]
        header_index = buffered.index(headers)
        for values in chain(buffered[header_index + 1:], rows):
            if any(str(value).strip() for value in values):
                yield {names[index]: values[index] if index < len(values) else ""
                       for index in range(len(names)) if names[index]}


def add(counter: dict[tuple[str, str], int], state: str, county: str, value: int) -> None:
    if state and county and value:
        counter[(state, county)] += value


def yearly_totals(archive: zipfile.ZipFile, year: int) -> tuple[dict[str, dict[tuple[str, str], int]], dict[str, Any]]:
    measures: dict[str, dict[tuple[str, str], int]] = defaultdict(lambda: defaultdict(int))
    stats: dict[str, Any] = {"crop_rows": 0, "farm_count_rows": 0, "unusable_geography_rows": 0}
    for row in workbook_sheet(archive, "county_data"):
        # Some FSA workbooks repeat their column labels within the tab.
        if norm_header(field(row, "state code", "state fips", "state")) in {"statecode", "statefips", "state"}:
            continue
        stats["crop_rows"] += 1
        state = field(row, "state code", "state fips", "state fips code", "state fp", "state")
        county = field(row, "county code", "county fips", "county fips code", "county fp", "county")
        if not state or not county:
            stats["unusable_geography_rows"] += 1
            continue
        state = state.zfill(2)
        county = state + county.zfill(3)[-3:] if len(county) <= 3 else county.zfill(5)
        crop = field(row, "crop", "commodity")
        use = field(row, "intended use", "intended_use").casefold().strip()
        prevented = integer(field(row, "prevented acres", "prevented planted acres"))
        planted_failed_value = field(row, "planted and failed acres", "planted_failed_acres", "planted/failed acres")
        if planted_failed_value:
            planted_failed = integer(planted_failed_value)
        else:
            planted_failed = integer(field(row, "planted acres")) + integer(field(row, "failed acres"))
        add(measures["fsa_planted_failed_acres"], state, county, planted_failed)
        add(measures["fsa_prevented_acres"], state, county, prevented)
        if use in {"forage", "grazing"}:
            add(measures["fsa_forage_grazing_acres"], state, county, planted_failed + prevented)
        if is_specialty(crop):
            add(measures["fsa_specialty_planted_failed_acres"], state, county, planted_failed)
            add(measures["fsa_specialty_prevented_acres"], state, county, prevented)

    seen: set[tuple[str, str]] = set()
    for row in workbook_sheet(archive, "all_farm_count"):
        if norm_header(field(row, "state code", "state fips", "state")) in {"statecode", "statefips", "state"}:
            continue
        stats["farm_count_rows"] += 1
        state = field(row, "state code", "state fips", "state fips code", "state fp", "state")
        county = field(row, "county code", "county fips", "county fips code", "county fp", "county")
        count_text = field(row, "farm count", "all farm count", "count", "farms")
        if not state or not county or not count_text:
            continue
        state = state.zfill(2)
        county = state + county.zfill(3)[-3:] if len(county) <= 3 else county.zfill(5)
        key = (state, county)
        if key in seen:
            raise RuntimeError(f"Multiple all_farm_count rows for {key} in {year}; refusing ambiguous farm total")
        seen.add(key)
        add(measures["fsa_farm_count"], state, county, integer(count_text))
    return measures, stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    config = read_json(CONFIG_PATH)
    discovered = discover_year_urls(config)
    state_year: dict[str, list[dict[str, Any]]] = defaultdict(list)
    county_year: dict[str, list[dict[str, Any]]] = defaultdict(list)
    provenance = []
    totals: dict[str, Any] = {}
    for year in range(int(config["first_crop_year"]), int(config["last_crop_year"]) + 1):
        key = str(year)
        url = discovered.get(key)
        if not url:
            raise RuntimeError(f"Could not discover a January release ZIP for crop year {year} on the FSA source page")
        path = RAW / f"fsa_crop_acreage_{year}.zip"
        meta = download(url, path, args.refresh, int(config["cache_max_age_days"]), int(config["http_timeout_seconds"]), int(config["download_chunk_bytes"]))
        yearly, stats = {}, {}
        with zipfile.ZipFile(path) as archive:
            yearly, stats = yearly_totals(archive, year)
        for measure_id, geos in yearly.items():
            state_values: dict[str, int] = defaultdict(int)
            for (state, county), value in sorted(geos.items()):
                if value:
                    state_values[state] += value
                    county_year[measure_id].append({"county_fips": county, "measure_year": year, "measure_value": value})
            for state, value in sorted(state_values.items()):
                state_year[measure_id].append({"state_fips": state, "measure_year": year, "measure_value": value})
        totals[key] = stats
        provenance.append({"measure_year": year, **meta})
        print(f"Processed FSA crop year {year}")
    for scope, data in (("state", state_year), ("county", county_year)):
        for measure_id, rows in data.items():
            write_json(OUT / f"{measure_id}_{scope}_counts_by_year.json", rows)
    write_json(OUT / "qa_summary.json", {
        "generated_at_utc": now(), "source_system": config["source_system"],
        "source_page": config["source_page"], "release_as_of": config["release_as_of"],
        "specialty_crop_definition": config["specialty_crop_definition"],
        "measure_years": totals, "specialty_crop_rule": "Name matching against USDA AMS definition examples and crop families; excludes documented non-specialty field crop terms. The AMS examples are not exhaustive.",
    })
    write_json(OUT / "manifest.json", {"generated_at_utc": now(), "source_page": config["source_page"], "releases": provenance,
        "outputs": [p.name for p in OUT.glob("*_counts_by_year.json")]})
    return 0


CONFIG_PATH = HERE / "config.json"

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError, KeyError, zipfile.BadZipFile, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
