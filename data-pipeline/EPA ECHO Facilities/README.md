# EPA ECHO Facilities preparation

This local Python pipeline downloads EPA's **FRS Facilities and Linkages** ZIP and the Census Bureau's **2026 TIGER/Line county boundaries**. It reads the required EPA CSVs directly from the archive, uses the detailed county polygons to resolve facility counties from coordinates, and writes static-app-ready counts and facility locations.

## Measure definition

`EPA ECHO Facilities` counts distinct EPA FRS `REGISTRY_ID` values that have both a row in `FRS_FACILITIES.csv` and at least one row in `FRS_PROGRAM_LINKS.csv`. A facility is counted once even when it links to multiple EPA program records. The pipeline uses EPA's FRS Registry ID as `source_id` and creates a separate internal `location_id`.

State totals use the facility's state code. Program-link `FIPS_CODE` values may be numeric county FIPS or EPA's two-letter state abbreviation plus three-digit county code (for example, `OK003`); the pipeline normalizes both forms and verifies the resulting code exists in the pinned TIGER county layer. For county assignment, a unique TIGER county containing the EPA coordinate is used when it agrees with the facility state. This spatial result resolves conflicting, missing, and mismatched program-link FIPS. When no usable TIGER point match exists, one valid program-link FIPS matching the facility state is used as a fallback. Points intersecting multiple counties on a boundary use a matching program-link FIPS when it selects one county; otherwise the county remains unresolved. QA reports original program-link FIPS issues, the number resolved by TIGER, and final counts still lacking coordinates or county FIPS.

The pipeline does not produce yearly measure results. This download is treated as a current source snapshot; it does not provide the annual effective/end-date history needed to define a time series.

## Run locally

Requires Python 3.10 or newer. Install the small GIS dependencies once:

```powershell
python -m pip install -r requirements.txt
```

```powershell
cd "C:\Users\brian\Desktop\state_model\data-pipeline\EPA ECHO Facilities"
python pipeline.py
```

The pipeline is complete from a clean checkout: if an input archive is missing, it downloads it. A cached EPA archive is reused only when its download metadata and checksum are valid and it is at most 7 days old. The pinned TIGER 2026 archive is reused for up to 365 days. A stale, missing, or unverifiable cache is downloaded again.

Use `--refresh` to force fresh downloads of both sources:

```powershell
python pipeline.py --refresh
```

## Audit program-link geography

After the main pipeline has downloaded the EPA and Census archives, run the local audit when you want to compare program-specific location fields with the FRS facility address and coordinate-derived county:

```powershell
python audit_program_geography.py
```

The audit streams every program-link row, counts FIPS formats—including state abbreviation plus county code—and address/FIPS agreements by program acronym, and writes at most 25 discrepant example rows per acronym. It writes `data/output/audit/program_geography_summary.json` and `data/output/audit/program_geography_examples.csv`. It does not geocode addresses or change the measure outputs.

## Prepare and geocode facilities missing coordinates

The geocoding step is separate from the main measure build. It uses the cached EPA archive and only includes facilities linked to at least one ECHO program. It prefers the FRS facility address; when that address is missing or incomplete, it uses the first usable ECHO program-link physical address. Identical normalized street/city/state/ZIP inputs are deduplicated before submission.

First prepare and inspect the local queues without making network requests:

```powershell
python geocode_missing_facilities.py
```

Then submit pending unique addresses to the Census Geocoder in batches of no more than 10,000:

```powershell
python geocode_missing_facilities.py --submit
```

The script saves per-batch request and response files under `data/output/geocoding/`, so completed batches are reused on later runs and failed batches can be retried. The joined `facility_geocoding_results.csv` preserves the original FRS county and selected query address, Census match status/type, returned point and county FIPS, plus a comparison against local TIGER county polygons when the shared TIGER archive is available. Census coordinates are approximate address-range interpolations.

After the geocoding run completes, rebuild the measure:

```powershell
python pipeline.py
```

The pipeline merges only Census rows with `Match` status and a valid coordinate pair, and only when the geocoding summary's EPA archive checksum matches the archive used for the current build. It then derives county assignment using the same local TIGER and program-link rules as the existing coordinates. Ties, no-matches, invalid coordinates, stale geocoding results, and facilities without county assignment are excluded from app-ready location files and from both state and county counts. `qa_summary.json` reports the number excluded and the number of Census coordinate matches merged. The facility queue, Census responses, and joined geocoding CSV remain intermediate pipeline artifacts; the web layer should consume only the generated state counts, county counts, and location partitions.

The pipeline streams the CSVs from inside the EPA ZIP into a temporary SQLite database. It extracts only the TIGER shapefile components needed for point-in-county checks. EPA archives and generated outputs stay under this pipeline's ignored `data/` directory. The TIGER archive, extracted components, and a shared manifest stay under the ignored `data-pipeline/shared-data/geography/tiger/2026/` directory so other data processes can use the same vintage without running this pipeline first. The temporary SQLite database is removed after each run.

## Local files and generated outputs

All large or generated files are under the ignored `data/` directory:

- `data/raw/frs_downloads.zip` — unchanged source archive.
- `../shared-data/geography/tiger/2026/tl_2026_us_county.zip` — unchanged Census TIGER/Line county archive.
- `../shared-data/geography/tiger/2026/shapefile/` — extracted shapefile components used for spatial matching.
- `../shared-data/geography/tiger/2026/manifest.json` — shared source URL, vintage, checksum, CRS, and feature count.
- `data/output/state_counts.json` — count per state FIPS.
- `data/output/county_counts.json` — count per county FIPS.
- `data/output/locations/<state_fips>.json` — location records split by state.
- `data/output/qa_summary.json` — input counts, original link-FIPS exceptions, TIGER resolutions, and final counts without coordinates or county FIPS.
- `data/output/manifest.json` — measure and source provenance.

Count, QA, manifest, and small metadata JSON files use two-space indentation and CRLF line endings for easy inspection. State location partitions remain compact JSON because they contain millions of records and are intended for machine delivery. Internal `location_id` values are deterministic UUIDs derived from the source system and source ID, so repeat builds preserve identity while keeping `source_id` explicit. The files are not yet copied into the `web/` app because that layer's data-loading contract and deployment location have not been established.

## Source and acquisition notes

- Download endpoint: <https://echo.epa.gov/files/echodownloads/frs_downloads.zip>
- EPA field summary: <https://echo.epa.gov/tools/data-downloads/frs-download-summary>
- TIGER/Line 2026 county archive: <https://www2.census.gov/geo/tiger/TIGER2026/COUNTY/tl_2026_us_county.zip>
- Census 2026 TIGER/Line documentation: <https://www.census.gov/geographies/mapping-files/time-series/geo/tiger-line-file.2026.html>
- Census says TIGER/Line 2026 county boundaries and names are as of January 1, 2026.
- EPA's national ECHO downloads are refreshed weekly, so the configured 7-day cache window is the initial default. The TIGER cache is keyed by the pinned 2026 vintage and has a 365-day refresh window.
- EPA describes this as the ECHO-linked FRS subset, not the complete FRS download. The download page describes ECHO national datasets as refreshed weekly.
- `config.json` holds both source URLs, source metadata, measure identifiers, and state-to-FIPS mapping.
- Each source archive's SHA-256, retrieval time, cache status, and cache age are recorded in QA/manifest output. If either source changes its endpoint or file naming, update the configuration after checking the source documentation.
