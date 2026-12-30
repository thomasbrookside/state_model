# ICIS Air Violations

This pipeline creates separate HPV and FRV facility counts by state, county, and year from EPA ECHO's ICIS-Air national download. Geography comes from the existing EPA ECHO Facilities location partitions; this pipeline does not create location records.

## Definitions and joins

- Source archive: EPA `ICIS-AIR_downloads.zip`.
- Classify case-file rows by `ENF_RESPONSE_POLICY_CODE` (`HPV` or `FRV`).
- Join `ICIS-AIR_VIOLATION_HISTORY.PGM_SYS_ID` to `ICIS-AIR_FACILITIES.PGM_SYS_ID`, then use `REGISTRY_ID` to match `source_id` in the existing ECHO location partitions.
- Count distinct facilities (`REGISTRY_ID`), not case rows.
- For HPVs, include each calendar year touched by the inclusive interval from `HPV_DAYZERO_DATE` through `HPV_RESOLVED_DATE`. An unresolved HPV is treated as ongoing through the build year.
- For FRVs, assign the facility to the year of `EARLIEST_FRV_DETERM_DATE`.
- State and county totals count each distinct facility once across all available history; annual totals count it once per geography and applicable year.
- Records without an FRS facility mapping, app-ready county assignment, or required usable date are omitted from geographic counts and reported in QA.

The pipeline uses `COMP_DETERMINATION_UID` as the case identity, with `ACTIVITY_ID` as a fallback, scoped to program ID and policy type to avoid key collisions. Repeated source rows for a case are collapsed.

## Run

Build EPA ECHO Facilities first so its location partitions exist. Python 3.10+ is required; this script uses only the standard library.

```powershell
cd "C:\Users\brian\Desktop\state_model\data-pipeline\ICIS Air Violations"
python pipeline.py
```

The EPA archive is checksum-verified and cached for up to seven days under the measure's ignored `data/raw/` directory. Use `python pipeline.py --refresh` to download it again.

Outputs are kept in separate `data/output/hpv/` and `data/output/frv/` directories, each with state, county, and annual state/county JSON counts. `data/output/qa_summary.json` reports coverage and exclusions; `manifest.json` records source provenance.

## Source documentation

- [ICIS-Air Download Summary and Data Element Dictionary](https://echo.epa.gov/tools/data-downloads/icis-air-download-summary)
- [ECHO Data Downloads](https://echo.epa.gov/tools/data-downloads)
