# USDA 2022 Census of Agriculture animal inventory

This pipeline creates seven fixed 2022 inventory measures for state and county geographies. It has no annual series. Data comes from USDA NASS Quick Stats with Census source and 2022 filters. API key contents are read from the ignored repository-root `NASS_API.txt`; keys are never logged or included in outputs.

## Measure definitions

- Cattle Inventory: `CATTLE, INCL CALVES - INVENTORY`.
- Hog Inventory: `HOGS - INVENTORY`.
- Sheep Inventory: `SHEEP, INCL LAMBS - INVENTORY`.
- Goat Inventory: `GOATS - INVENTORY`.
- Horse Inventory: `EQUINE, HORSES & PONIES - INVENTORY`.
- Poultry Inventory: sum the 18 top-level bird/fowl inventory items listed in `pipeline.py`, including chicken types and other poultry species.
- Animal Inventory: sum the 12 top-level non-bird inventory items listed in `pipeline.py`: alpacas, bison, cattle, deer, elk, horses/ponies, mules/burros/donkeys, goats, hogs, llamas, rabbits, and sheep. Bee colonies are excluded because the source unit is colonies rather than individual animals. Subcategories of cattle, goats, and sheep are excluded to avoid double-counting their total inventory items.

All measures use rows in the `TOTAL` domain with `NOT SPECIFIED` domain category. `OPERATIONS` rows are excluded. NASS county code 998 (`OTHER (COMBINED) COUNTIES`) is excluded because it has no individual county geography in the project's TIGER boundaries. Alaska's `county_code` is used when `county_ansi` is blank.

Per user instruction, disclosure-suppressed values such as `(D)` count as zero. A source item not returned for a geography also contributes zero. The QA file records these rules and suppression counts. Values are head counts, except rabbits use the source's `NUMBER` unit, also a count of animals.

## Run

From the repository root, run:

```powershell
.\run_usda_2022_ag_census.bat
```

The BAT file runs discovery, measure aggregation, then the shared web exporter, and pauses when it finishes. The discovery script partitions both county and state-level queries by state because nationwide queries exceed NASS's 50,000-record limit. It caches county responses under ignored `data/discovery/state_cache/` and state-level responses under `data/discovery/state_level_cache/`. Pass `--refresh` to force discovery requests again. It skips data requests when a state's `get_counts` result is zero.

For discovery only:

```powershell
cd "C:\Users\brian\Desktop\state_model\data-pipeline\USDA 2022 Census of Agriculture"
python discover_quickstats_inventory.py
```

## Outputs

Discovery outputs under ignored `data/discovery/`:

- `quickstats_2022_county_inventory.json` and `quickstats_2022_state_inventory.json` — retained top-level total-domain inventory records.
- `inventory_item_catalog.csv` — source item labels, units, record counts, and suppressed counts.
- `discovery_manifest.json` — API filters, retrieval time, counts, and checksums.

Measure outputs under ignored `data/output/`:

- `<measure_id>_county_counts.json` and `<measure_id>_state_counts.json` — rows keyed by `measure_id` and geography FIPS, with `measure_value`.
- `qa_summary.json` — source rows, coverage, definitions, suppression handling, and exclusions.
- `manifest.json` — discovery input checksums and generated output names.

`build_web_data.py` reads the fixed totals into shared `web/data/counties.json` and `web/data/states.json`. Measure choices are registered under `Department of Agriculture Data` / `2022 Census of Agriculture` in `web/measure_options.csv`.

## Source

- USDA NASS, [Quick Stats API documentation](https://quickstats.nass.usda.gov/api/). API filters are `source_desc=CENSUS`, `sector_desc=ANIMALS & PRODUCTS`, `year=2022`, `statisticcat_desc=INVENTORY`, with county and state aggregate levels.
- USDA NASS, [2022 Census of Agriculture](https://www.nass.usda.gov/Publications/AgCensus/2022/), the underlying five-year Census release.
- API terms require the application to state: “This product uses the NASS API but is not endorsed or certified by NASS.”
