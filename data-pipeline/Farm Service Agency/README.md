# Farm Service Agency measures

This pipeline reads the FSA Crop Acreage Data page's January final release for each crop year from 2016 through 2025. It aggregates county_data rows by state and county and reads farm counts from all_farm_count. It writes annual state and county measure values; the web exporter applies the `slowly_changing` aggregation type and selects the latest available crop year for each geography.

## Measures

- Planted and Failed Acres: sum of the planted and failed acreage field.
- Prevented Acres: sum of prevented acreage.
- Forage and Grazing Acres: planted and failed plus prevented acreage where intended use is forage or grazing.
- Specialty Crop Planted and Failed Acres and Specialty Crop Prevented Acres: corresponding acreage sums for crops matched to the USDA AMS specialty crop definition examples and crop families.
- Farm Count: value from all_farm_count by county.

The AMS definition says its crop examples are not exhaustive. The specialty crop matcher is therefore a documented name based approximation, and this limitation is recorded in `data/output/qa_summary.json`.

## Run

```powershell
cd "C:\Users\brian\Desktop\state_model\data-pipeline\Farm Service Agency"
python pipeline.py
```

The pipeline discovers release ZIP URLs from the official index page, caches verified downloads under ignored `data/raw/`, and writes compact annual measure outputs to ignored `data/output/`. Use `python pipeline.py --refresh` to reacquire the releases.

## Sources

- FSA [Crop Acreage Data](https://www.fsa.usda.gov/tools/informational/freedom-information-act-foia/electronic-reading-room/frequently-requested/crop-acreage-data)
- USDA AMS [Specialty Crop Definition](https://www.ams.usda.gov/sites/default/files/media/USDASpecialtyCropDefinition.pdf)
