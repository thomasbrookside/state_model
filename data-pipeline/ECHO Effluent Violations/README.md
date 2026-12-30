# ECHO Effluent Violations

This pipeline writes the `echo_effluent_violations` measure to its own output directory. It creates state and county totals, annual state and county counts, and a compact event-level CSV keyed by FRS Registry ID. The EPA ECHO Facilities measure keeps its outputs in its own directory; combining measures is left to the web layer.

## Definition and joins

- Source: EPA’s public ICIS-NPDES national downloads, refreshed weekly.
- Filter `NPDES_EFF_VIOLATIONS.csv` to `VIOLATION_CODE = E90`.
- Count distinct `NPDES_VIOLATION_ID` values. The event date is `MONITORING_PERIOD_END_DATE`.
- Join `NPDES_ID` to `ICIS_FACILITIES.csv`, then use `FACILITY_UIN` as the FRS Registry ID.
- Join that FRS ID to `source_id` in the existing EPA ECHO Facilities location partitions to obtain `state_fips` and `county_fips`.

This reuses the existing county assignment and geocoding decisions. Violations without a facility mapping or an app-ready county are excluded from geographic totals and counted in `data/output/qa_summary.json`. `e90_violations_by_facility.csv` preserves the FRS Registry ID, NPDES violation ID, NPDES permit ID, and monitoring-period end date for each joined E90 record. This pipeline does not create or modify location partitions.

## Run

Run the EPA ECHO Facilities pipeline first so its location partitions exist. Python 3.10+ is required; this script uses only the standard library.

```powershell
cd "C:\Users\brian\Desktop\state_model\data-pipeline\ECHO Effluent Violations"
python pipeline.py
```

EPA ZIP files are checksum-verified and cached for up to seven days under the measure’s ignored `data/raw/` directory. Use `python pipeline.py --refresh` to download both again. The 2.5 GB effluent-violations archive requires substantial temporary disk space.

The pipeline writes these separate measure outputs:

- `data/output/state_counts.json`
- `data/output/county_counts.json`
- `data/output/state_counts_by_year.json`
- `data/output/county_counts_by_year.json`
- `data/output/e90_violations_by_facility.csv`

QA and source provenance are written to this measure’s `data/output/` folder. No location file is created.

## Source documentation

- [ECHO Data Downloads](https://echo.epa.gov/tools/data-downloads)
- [ICIS-NPDES Download Summary and Data Element Dictionary](https://echo.epa.gov/tools/data-downloads/icis-npdes-download-summary)
