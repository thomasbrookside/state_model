# US Forest Service acreage

This pipeline creates two slowly changing acreage measures for states and counties:

- **Forest Service Owned Acreage** sums source polygons classified `USDA FOREST SERVICE` across all National Forest System land unit types.
- **National Grasslands Acreage** sums the same owned polygons when `nfslandunittype` contains `grassland`.

Both values are acres. The Forest Service's Forests by the Numbers layer is an annual snapshot that is coordinated with the Land Areas Report. The project stores the latest snapshot only; it does not create an annual series. Non-Forest Service ownership polygons are excluded from both measures, including private and other agency inholdings.

## Geography and processing

The source layer is already divided by political boundaries and exposes `statename`, `countyname`, and `gis_acres`. The pipeline downloads only records where `ownerclassification` is `USDA FOREST SERVICE`, caches the returned attributes and geometries under the ignored `data/raw/` folder, maps state and county names to shared 2026 Census TIGER FIPS, and sums acres by county and state. County names are normalized for common suffixes and Connecticut planning-region aliases. If an older source county label does not match current TIGER geography, the pipeline intersects that source geometry with the current TIGER county-equivalent polygons and allocates its acreage by the intersected area. Any rows that still cannot be matched are listed in `qa_summary.json` and reported to stderr. Acres are summed before rounding to whole acres.

The pipeline streams the cached feature collection, simplifies each source geometry with topology preservation, and writes county-partitioned JSON Lines files under `data/output/polygons/`. Source features follow political boundaries except for obsolete county labels, which are clipped to current county-equivalent boundaries during the fallback above. The web exporter converts these to county-specific GeoJSON chunks targeting 4 MB each; the browser fetches only the selected county's chunks. The grasslands measure contains only national grassland features.

The source is a read-only Forest Service analytical layer, not a legal title record. Its description says the layer integrates National Forest System land units and is updated annually to align with the Land Areas Report. The owned measure follows the layer's explicit Forest Service versus Non-Forest Service ownership classification.

## Run

From the repository root:

```powershell
python -m pip install -r "data-pipeline/EPA ECHO Facilities/requirements.txt"
python "data-pipeline/US Forest Service Acreage/pipeline.py"
python build_web_data.py
```

The pipeline uses `pyshp` and Shapely, which are listed in the existing EPA facilities requirements. The first source download is large; the pipeline caches it locally and reuses it for up to one year unless `--refresh` is passed.

Pass `--refresh` to replace the cached source snapshot:

```powershell
python "data-pipeline/US Forest Service Acreage/pipeline.py" --refresh
```

## Outputs

Under the ignored `data/output/` folder, the pipeline writes state and county count JSON files for each measure, county polygon feature collections, `qa_summary.json`, and `manifest.json`. The shared web exporter reads these counts into `web/data/states.json` and `web/data/counties.json`, then writes compact county-specific polygon files under `web/data/locations/`. No annual measure files are produced.

## Source

- USDA Forest Service, [Forests by the Numbers acreage feature layer](https://apps.fs.usda.gov/ArcX/rest/services/EDW/EDW_LandsAreaStatistics_01/MapServer/0)
- USDA Forest Service, [FSGeodata Clearinghouse boundaries catalog](https://data.fs.usda.gov/geodata/edw/datasets.php?dsetCategory=boundaries)
- Census Bureau TIGER/Line county boundaries shared by this project, used only to resolve source state/county names to FIPS.
