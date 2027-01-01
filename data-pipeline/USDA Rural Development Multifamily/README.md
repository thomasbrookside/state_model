# USDA Rural Development Multifamily Units

This pipeline creates six annual units measures from USDA Rural Development's public active project CSV: all properties, elderly rental codes, Section 515, Section 514 farm labor, revitalization, and tax credit. The repeated Section 515 item in the request is implemented once. Each unit is `Project_Size`. For the tax credit measure, the current source field `Tax_Status_Indicator` is used as the yes/no tax-credit status; the pipeline also accepts the older/alternate `Tax_Credit_Indicator` header.

## Time and geography

The source's `Date_Of_Operation` is the start date. A project contributes in year Y when its date is on or before January 1 of Y. Thus a project that began after January 1 first appears in the following year. The pipeline emits the most recent ten calendar years, including the current year. Annual state and county values sum units for projects qualifying by that year's January 1. These are slowly changing measures: the map displays each geography's latest available annual value, not a sum across years.

Source state and county FIPS are normalized to two and three digits. Rows without a usable state/county FIPS, valid `Project_Size`, or operation date are excluded from counts and locations. A location requires valid source latitude and longitude; its display name is `Project_Name - Project_Size Units` (with a fallback name if the project name is blank). Properties with missing coordinates remain included in state and county counts. No external geography assignment is used because the source provides FIPS.

## Run

From the repository root:

```powershell
python "data-pipeline/USDA Rural Development Multifamily/pipeline.py"
python build_web_data.py
```

On first run the script downloads the CSV into the ignored `data/source/` directory. Later runs reuse that local snapshot; delete it to fetch a fresh source snapshot.

## Outputs

All inputs and pipeline outputs are under ignored `data/`:

- `source/mfhd_active_projects.csv` — downloaded source snapshot.
- `output/<measure_id>_state_counts_by_year.json` and `output/<measure_id>_county_counts_by_year.json` — annual counts keyed by measure and FIPS.
- `output/<measure_id>_locations.json` — located properties for each measure, including name, coordinates, units, and included years.
- `output/qa_summary.json` and `output/manifest.json` — exclusions, coverage, source checksum, and outputs.

The shared web exporter reads the annual files into `web/data/state_years.json` and `web/data/county_years.json`, aggregates totals into `web/data/states.json` and `web/data/counties.json`, and writes state-partitioned location files under `web/data/locations/<measure_id>/`.

## Source

USDA Rural Development, [Multifamily Section 515 and Section 514 property characteristics](https://catalog.data.gov/dataset/usda-rural-development-multifamily-section-515-rural-rental-housing-and-section-514-farm-l). The catalog identifies the active projects CSV as its public CSV resource.
