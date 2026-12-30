#!/usr/bin/env python3
"""Build active ICIS-Air facilities by pollutant with RSEI inhalation weights."""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import urllib.error
import urllib.request
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

try:
    from openpyxl import load_workbook
except ImportError:  # a clear runtime message is emitted by main()
    load_workbook = None

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
DATA_DIR = HERE / "data"
RAW_DIR = DATA_DIR / "raw"
OUTPUT_DIR = DATA_DIR / "output"
ARCHIVE_PATH = RAW_DIR / "icis_air_downloads.zip"
RSEI_PATH = RAW_DIR / "toxicity_data_rsei_v2312.xlsx"
OVERRIDE_PATH = HERE / "pollutant_cas_overrides.csv"
ACTIVE_AIR_OPERATING_STATUS_CODES = ("OPR", "SEA")
USER_AGENT = "state-model-data-pipeline/0.1 (local research tool)"


def read_csv_member(archive: zipfile.ZipFile, filename: str):
    matches = [n for n in archive.namelist() if Path(n).name.casefold() == filename.casefold()]
    if len(matches) != 1:
        raise RuntimeError(f"Expected exactly one {filename} in ICIS-Air archive; found {len(matches)}")
    with archive.open(matches[0]) as raw:
        reader = csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline=""))
        if not reader.fieldnames:
            raise RuntimeError(f"{filename} has no header row")
        for row in reader:
            yield {str(k or "").strip().upper(): str(v or "").strip() for k, v in row.items()}


def acquire(url: str, destination: Path, refresh: bool, require_zip: bool = False) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and not refresh and (not require_zip or zipfile.is_zipfile(destination)):
        return destination
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=180) as response, destination.open("wb") as out:
            while chunk := response.read(1024 * 1024):
                out.write(chunk)
    except (OSError, urllib.error.URLError) as exc:
        destination.unlink(missing_ok=True)
        raise RuntimeError(f"Could not download source from {url}: {exc}") from exc
    if require_zip and not zipfile.is_zipfile(destination):
        destination.unlink(missing_ok=True)
        raise RuntimeError(f"Downloaded file from {url} is not a ZIP archive")
    return destination


def normalize_cas(value: str) -> str:
    value = value or ""
    # Spreadsheet readers may expose integer CAS cells as 1234567.0.
    if re.fullmatch(r"\d+\.0+", value.strip()):
        value = value.split(".", 1)[0]
    digits = re.sub(r"\D", "", value or "").lstrip("0")
    return digits


def canonical_header(value: object) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", str(value or "").strip().upper()).strip()


def identify_column(headers: list[object], kind: str) -> object:
    names = [(h, canonical_header(h)) for h in headers]
    if kind == "cas":
        exact = {"CAS", "CAS NUMBER", "CAS RN", "CAS REGISTRY NUMBER", "CHEMICAL ABSTRACTS SERVICE NUMBER", "CHEMICAL ABSTRACT SERVICE NUMBER"}
        candidates = [h for h, n in names if n in exact or ("CAS" in n and ("NUMBER" in n or "REGISTRY" in n or n == "CAS"))]
    else:
        exact = {"ITW", "INHALATION TOXICITY WEIGHT", "INHALATION TOXICITY WEIGHT ITW", "RSEI INHALATION TOXICITY WEIGHT"}
        candidates = [h for h, n in names if n in exact or ("INHALATION" in n and ("TOXICITY" in n or "WEIGHT" in n))]
    if len(candidates) != 1:
        label = "CAS number" if kind == "cas" else "inhalation toxicity weight (ITW)"
        raise RuntimeError(f"Could not uniquely identify the {label} column in the RSEI workbook. Headers found: {headers!r}")
    return candidates[0]


def load_rsei(path: Path) -> tuple[dict[str, str], dict[str, object]]:
    if load_workbook is None:
        raise RuntimeError("Reading the RSEI workbook requires openpyxl. Install project requirements.txt and rerun.")
    if not path.exists():
        raise RuntimeError(f"RSEI workbook not found: {path}")
    try:
        book = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:
        raise RuntimeError(f"Could not open RSEI workbook {path}: {exc}") from exc
    print("RSEI workbook sheets:", ", ".join(book.sheetnames))
    found: list[tuple[str, int, object, object, list[object]]] = []
    for sheet in book.worksheets:
        for row_num, row in enumerate(sheet.iter_rows(values_only=True), start=1):
            headers = list(row)
            try:
                cas_col = identify_column(headers, "cas")
                itw_col = identify_column(headers, "itw")
            except RuntimeError:
                continue
            print(f"RSEI header row: sheet={sheet.title!r}, row={row_num}, headers={headers!r}")
            found.append((sheet.title, row_num, cas_col, itw_col, headers))
            break
    if len(found) != 1:
        book.close()
        raise RuntimeError(f"Expected one RSEI sheet/header containing identifiable CAS and inhalation weight columns; found {len(found)}. Sheets: {book.sheetnames}")
    sheet_name, header_row, cas_col, itw_col, _ = found[0]
    sheet = book[sheet_name]
    cas_index, itw_index = list(sheet.iter_rows(min_row=header_row, max_row=header_row, values_only=True))[0].index(cas_col), list(sheet.iter_rows(min_row=header_row, max_row=header_row, values_only=True))[0].index(itw_col)
    weights: dict[str, str] = {}
    duplicates: Counter[str] = Counter()
    for row in sheet.iter_rows(min_row=header_row + 1, values_only=True):
        cas = normalize_cas(str(row[cas_index] or ""))
        if not cas:
            continue
        duplicates[cas] += 1
        val = row[itw_index] if itw_index < len(row) else None
        if cas not in weights and val is not None and str(val).strip():
            weights[cas] = str(val).strip()
    book.close()
    duplicate_cas = {cas: n for cas, n in duplicates.items() if n > 1}
    if duplicate_cas:
        print(f"WARNING: RSEI contains {len(duplicate_cas)} duplicate normalized CAS values; first nonblank weight retained. Duplicates: {duplicate_cas}", file=sys.stderr)
    return weights, {"sheet": sheet_name, "header_row": header_row, "cas_column": str(cas_col), "weight_column": str(itw_col), "duplicate_normalized_cas": duplicate_cas}


def load_overrides(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"POLLUTANT_CODE", "RSEI_CAS"}
        if not reader.fieldnames or not required.issubset({h.upper() for h in reader.fieldnames}):
            raise RuntimeError(f"Override file must have columns POLLUTANT_CODE and RSEI_CAS: {path}")
        for row in reader:
            normalized = {k.upper(): (v or "").strip() for k, v in row.items() if k}
            code, cas = normalized.get("POLLUTANT_CODE", ""), normalize_cas(normalized.get("RSEI_CAS", ""))
            if code and cas:
                out[code] = cas
    return out


def write_unmatched(path: Path, rows: list[tuple[str, str, str, int]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["POLLUTANT_CODE", "POLLUTANT_DESC", "CAS", "FACILITIES_AFFECTED"])
        writer.writerows(sorted(rows, key=lambda r: (-r[3], r[0], r[1], r[2])))


def run(refresh: bool = False) -> None:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    archive_path = acquire(config["archive_url"], ARCHIVE_PATH, refresh, require_zip=True)
    rsei_path = acquire(config["rsei_url"], RSEI_PATH, refresh)
    weights, rsei_info = load_rsei(rsei_path)
    overrides = load_overrides(OVERRIDE_PATH)
    status_set = {x.upper() for x in ACTIVE_AIR_OPERATING_STATUS_CODES}
    facilities: dict[str, str] = {}
    with zipfile.ZipFile(archive_path) as archive:
        for row in read_csv_member(archive, "ICIS-AIR_FACILITIES.csv"):
            pgm, registry, status = row.get("PGM_SYS_ID", ""), row.get("REGISTRY_ID", ""), row.get("AIR_OPERATING_STATUS_CODE", "").upper()
            if pgm and registry and status in status_set:
                facilities[pgm] = registry
        pollutants = []
        for row in read_csv_member(archive, "ICIS-AIR_POLLUTANTS.csv"):
            if row.get("PGM_SYS_ID", "") in facilities:
                pollutants.append(row)
    grouped: dict[tuple[str, str], tuple[str, str]] = {}
    unmatched: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for row in pollutants:
        code = row.get("POLLUTANT_CODE", "")
        desc = row.get("POLLUTANT_DESC", "")
        cas = row.get("CHEMICAL_ABSTRACT_SERVICE_NMBR", "")
        registry = facilities[row["PGM_SYS_ID"]]
        normalized = normalize_cas(cas)
        target = overrides.get(code, normalized)
        weight = weights.get(target) if target else None
        if not weight:
            unmatched[(code, desc, cas)].add(registry)
            continue
        grouped[(registry, code)] = (desc, weight)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    output_path = OUTPUT_DIR / "rsei_weighted_facilities.csv"
    with output_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["REGISTRY_ID", "POLLUTANT_CODE", "POLLUTANT_DESC", "RSEI_INHALATION_WEIGHT"])
        for (registry, code), (desc, weight) in sorted(grouped.items()):
            writer.writerow([registry, code, desc, weight])
    unmatched_path = OUTPUT_DIR / "unmatched_pollutants.csv"
    write_unmatched(unmatched_path, [(code, desc, cas, len(facilities_set)) for (code, desc, cas), facilities_set in unmatched.items()])
    summary = {"active_status_codes": sorted(status_set), "active_facility_program_ids": len(facilities), "active_registry_ids": len(set(facilities.values())), "active_pollutant_rows": len(pollutants), "weighted_facility_pollutant_rows": len(grouped), "unmatched_pollutant_cas_rows": len(unmatched), "overrides_loaded": len(overrides), "rsei": rsei_info, "outputs": [str(output_path), str(unmatched_path)]}
    (OUTPUT_DIR / "qa_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"RSEI Weighted Facilities complete: {len(grouped)} weighted rows, {len(unmatched)} unmatched pollutant/CAS rows.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true", help="download fresh ICIS-Air and RSEI source files")
    args = parser.parse_args()
    try:
        run(args.refresh)
    except (OSError, RuntimeError, KeyError, zipfile.BadZipFile, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
