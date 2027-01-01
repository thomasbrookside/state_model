# Static measure viewer

The pages in this folder are a static site for GitHub Pages. `index.html` is the national by state page; `state.html` shows a selected state's counties; and `county.html` shows locations in the selected county over OpenStreetMap tiles. The measure selection and geographic path are carried in the page URL.

On a fresh page visit, the three linked dropdowns start unselected and the map waits for a measure choice. Navigation from one map page to another carries the current selection. Year charts show the ten calendar years ending in the year the page was opened, including that current year. The national map uses the `us-states.json` state outlines from the existing States project with D3's Albers USA projection, which places Alaska and Hawaii in their familiar insets. The Census TIGER territory shapes are drawn in separate insets along the bottom of the map.

## Build and publish data

Pipeline downloads, source tables, scratch data, and full pipeline outputs stay in the ignored `data-pipeline/*/data/` folders. The compact objects required by the site are written to the tracked `web/data/` folder by `build_web_data.py`.

Run the pipelines you need first, then from the repository root run:

```powershell
python build_web_data.py
```

The exporter reads existing pipeline outputs and the Census TIGER county shapefile in `data-pipeline/shared-data/geography/tiger/2026/shapefile/`. It writes shared state and county counts, annual counts, simplified county and state boundaries, and measure-specific location assets. Point locations are chunked by state, with a small index. Polygon locations are simplified in their source pipeline and exported as GeoJSON chunks partitioned by county, so the county page fetches only the selected county's polygons. Polygon chunks target 4 MB and are checked against the project's 50 MB per-file limit. The repository ignore rules leave pipeline inputs and intermediate data local while allowing compact web objects to be committed.

The exporter uses `shapely` and reads TIGER boundaries with `pyshp` or the GDAL bindings in an OSGeo/QGIS Python installation. Install the EPA ECHO Facilities requirements if needed:

```powershell
python -m pip install -r "data-pipeline/EPA ECHO Facilities/requirements.txt"
```

The CSV `measure_options.csv` controls the linked owner, source, and folder dropdowns. Its `measure_key` must match an ID present in the exported web objects. Its `location_type` is `none`, `point`, or `polygon`; the county page uses it to select the matching renderer. Its `aggregation_type` column identifies `cumulative` measures, whose Total sums yearly values, and `slowly_changing` measures, whose Final uses the latest yearly value for each geography. ACS 5-year estimates use the latest release available when the Census pipeline runs and the preceding nine releases. The ICIS Air folder represents HPV and FRV together as a deduplicated facility count by geography and year. RSEI geographic totals sum each geocoded facility's pollutant weights.

The Census Bureau now requires a free API key for Census API data queries. Request one at <https://api.census.gov/data/key_signup.html> and set it as the `CENSUS_API_KEY` user environment variable before running `run_census_pipeline.bat`. Do not commit the key to this repository.

Open `index.html` through a local static server or the published GitHub Pages site. The OSM tile layer requires an internet connection and includes the required OpenStreetMap attribution.
