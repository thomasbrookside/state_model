# RSEI Weighted Facilities

Creates one row per active FRS facility (`REGISTRY_ID`) and pollutant code, with the RSEI inhalation toxicity weight matched by CAS number.

## Sources and joins

- ICIS-Air archive: `ICIS-AIR_downloads.zip`, using `ICIS-AIR_FACILITIES.csv` and `ICIS-AIR_POLLUTANTS.csv`.
- RSEI workbook: `toxicity_data_rsei_v2312.xlsx`.
- The facility status allowlist is `ACTIVE_AIR_OPERATING_STATUS_CODES` at the top of `pipeline.py` (`OPR`, `SEA`). Facility pollutants are joined on `PGM_SYS_ID` only after the active facility filter, then aggregated to `REGISTRY_ID`.
- CAS values on both sides are normalized to digits with leading zeros removed. Blank CAS values never match. Optional overrides in `pollutant_cas_overrides.csv` map `POLLUTANT_CODE` to `RSEI_CAS`.
- The workbook sheet names and detected header row are printed on each run. The pipeline stops with a clear error if it cannot uniquely identify a CAS and inhalation toxicity weight column. Duplicate normalized RSEI CAS values are reported to stderr.
- Rows without an inhalation weight are excluded from the weighted output and listed in `unmatched_pollutants.csv`, with distinct affected facility counts.

## Run

Python 3.10+ and `openpyxl` are required. From this folder:

```powershell
python -m pip install -r requirements.txt
python pipeline.py
```

Source files are downloaded and cached in `data/raw/`. Use `python pipeline.py --refresh` to fetch both sources again. If needed, create `pollutant_cas_overrides.csv` alongside the script with this header and rows:

```csv
POLLUTANT_CODE,RSEI_CAS
example-code,123456
```

Outputs are `data/output/rsei_weighted_facilities.csv`, `data/output/unmatched_pollutants.csv`, and `data/output/qa_summary.json`.
