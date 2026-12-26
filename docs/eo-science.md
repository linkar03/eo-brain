# EO science: scenes, radiometry, resampling, areas

[README](../README.md) · [Architecture](architecture.md) · **EO science** · [Skills](skills-and-progressive-disclosure.md) · [Voice](voice-architecture.md) · [MCP and Google Cloud](mcp-and-enterprise-gcp.md) · [MCP demo](mcp-demo.md) · [Evals and limitations](evals-and-limitations.md) · [Development](development.md)

How a satellite figure is made here, from the choice of the scenes to the hectares in a reply, and what was
measured to check each step. Every measurement has its date, its area and the code path it went through. The
module names are under `backend/`.

| Question | Section |
|---|---|
| Which scenes are loaded, and how much of the area do they cover? | [Scenes and coverage](#scenes-and-coverage) |
| How does a pixel value become reflectance? | [Radiometry](#radiometry-from-pixel-values-to-reflectance) |
| What does a 60 m pixel stand for? | [Resampling at 60 m](#resampling-at-60-m) |
| How much green, how much water? | [Index values](#index-values-how-much-green-how-much-water) |
| How many zones, and how much area? | [Flood and LISA](#flood-and-lisa-zones-and-areas) |

What these methods do not do is in [Limitations](evals-and-limitations.md#limitations).

## Scenes and coverage

### Why this changed

The pipeline used to ask the catalogue only for scenes whose tile-level cloud cover (`eo:cloud_cover`, one number for a 110 km Sentinel-2 tile) was under 30%. In a cloudy month that can leave one scene for an area that other scenes saw clearly. An NDVI request for the Casentino valley (box `11.572, 43.509, 11.987, 43.878`, 60 m, 2026-10-28 to 2026-11-27) found 27 scenes, kept one, and drew a result over 7.3% of the area. The job reported plain success.

### How scenes are chosen (`eo_brain/core/scenes.py`)

The per-pixel cloud mask (Sentinel-2 SCL) is the real filter; the scene-level cloud cover is only a ranking and a loose bound.

1. Search the window with no cloud filter.
2. Drop scenes whose tile-level cloud cover is 95% or more. Keep at most the 16 clearest scenes of each tile.
3. Screen the rest: read only the mask band of each, at a coarse resolution (at most 256 pixels on the longer side), over the requested box. This gives, per scene, where it has data and where it is clear.
4. Group the scenes by acquisition day, as the loader does (one time slice per day). Within a day, drop a scene that adds data over less than 0.5% of the area: overlapping tiles of one pass hold the same pixels.
5. Pick days greedily. Each step takes the day that adds the most clear pixels where the area has no clear view yet, then where it has fewer than three. It stops when no day adds at least 0.5% of the area, or when the next day would exceed the budget. When several days are within 10% of the best gain, the one farthest in time from the days already picked wins, so a clear month is sampled across the window.
6. `flood` is different: it keeps each pixel's maximum water index over time, so the one day a flood was visible matters, not three views of each pixel. For `flood` (and any request with `composite_method: "max"`), every clear view counts the same with no target, and every day that adds clear pixels is kept, within the same budget (`selection_for`).

The work is bounded: the picked scenes together hold data for at most 10 times the requested area, and at most 40 scenes are opened. Only the picked scenes are loaded at full resolution, and the per-pixel mask and the composite (median, or maximum for `flood`) apply as before. If the provider has no mask band, or the screening fails, the clearest scenes by tile-level cloud cover are taken instead (at most 10). The loader now also uses odc-stac's settings for cloud-hosted files (`configure_rio(cloud_defaults=True)`: no directory listing on open, HTTP retries), which alone cut the Casentino run from 46 s to about 20 s.

Measured on 2026-11-27 with the API image (`docker run`, real Earth Search catalogue, `element84-s2`, 60 m; the pipeline function called directly, no API or database):

| Case | Before | After |
|---|---|---|
| Casentino NDVI, 2026-10-28 to 2026-11-27 (cloudy) | 1 scene of 27; 7.3% of the area; 4 to 5 s | 8 scenes on 8 days; 84.4% of the area (the remaining 15.6% was cloud-masked on every day); 17 to 20 s |
| Valencia NDVI, box `-0.6, 39.3, -0.2, 39.6`, July 2026 (clear) | 24 scenes on 7 days; 100%; 23 to 26 s | 4 scenes on 4 days; 99.9%; 13 to 16 s |
| Casentino `flood`, same month | 1 scene; 7.2%; 5 s | the same 8 scenes on 8 days; 84.4%; 19.5 s |
| Valencia `flood`, same month | 24 scenes on 7 days; 99.9%; 26 s | 9 scenes on 9 days; 100%; 22 s |

- Peak memory (NDVI): Casentino about 285 MB before and 545 MB after; Valencia about 490 MB before and 480 MB after.
- On the clear case the NDVI composite now uses 4 of the 7 clear days. Mean NDVI moved from 0.231 to 0.233; the mean absolute per-pixel difference from the 7-day composite is 0.026 (95th percentile 0.115).
- Valencia `flood`: alert pixels 11,924 before and 11,863 after; flagged area 355.3 km² before and 355.4 km² after. Run with the NDVI rule (4 days), the same request flagged only 9,611 alert pixels, which is why `flood` keeps every day.
- Casentino over 60 days (to 2026-11-27) reaches 99.9% with 3 scenes in 15.5 s. Over the 7 days from 2026-11-10 to 2026-11-17 it reaches 5.3% and is flagged as low coverage.

### Coverage is part of every result (`eo_brain/core/coverage.py`)

- **What is measured.** The share of the requested box (in WGS84, as asked) whose pixels have a value in the result: at least one cloud-free observation passed the mask. For `flood` and `lisa`, whose class layers write 0 for both "none" and "no data", it is read from the index they are computed from. It is rounded down to 0.1%.
- **Why the rest is blank.** The uncovered part is split in two: pixels the loaded scenes saw but the mask removed on every day (cloud, shadow, snow), and pixels outside the footprint of every loaded scene.
- **Where it is stored.** The job's `result.coverage` (returned by `GET /jobs/{job_id}`) holds `coverage_pct`, `low_coverage`, `uncovered_masked_pct`, `uncovered_no_data_pct`, the scene counts (`scenes_found`, `scenes_too_cloudy`, `scenes_checked`, `scenes_with_clear_pixels`, `scenes_used`), the acquisition days (`acquisition_days_with_data`, `first_date_with_data`, `last_date_with_data`) and the selection details (`selection`: method, picked days, scene ids).
- **What the user sees.** The job's message always states the coverage, for example *"Completed: cloud-free data covers 84.4% of the requested area (8 acquisition days, 2026-10-29 to 2026-11-20)."*
- **Low coverage is not a silent success.** Below 80%, the job still completes, but `low_coverage` is true, the chat badge reads "Map updated: partial coverage" in amber, and the message gives the reason and what to try. Replaying the old filter on the Casentino case gives: *"Completed with partial coverage: cloud-free data covers only 7.2% of the requested area (1 acquisition day, 2026-10-29). Reason: 0.3% of the area was masked out (cloud, shadow, snow) on every day loaded; 92.4% was outside the footprint of the scenes loaded. A longer time window may cover more of it."* A job with no covered pixel at all fails, with the scene counts in its message.
- **Why 80%.** Below it, a fifth or more of the area is blank: the map shows large holes, and every area figure (hectares at alert, mean index) describes a smaller area than the one asked for. Above it, the gaps are mostly what the mask removes even in a good month: cloud remnants and their shadows, snow, and water or shadowed slopes it is unsure about. A higher threshold would fire on most mountain analyses and stop meaning anything. The constant is `LOW_COVERAGE_PCT`; the view comments state the same number, and a DB test checks that they agree.
- **The agents can read it.** The data agent's view `agent.analyses` has the columns `coverage_pct`, `low_coverage`, `uncovered_masked_pct`, `uncovered_no_data_pct`, `scenes_found`, `scenes_too_cloudy`, `scenes_checked`, `scenes_with_clear_pixels`, `scenes_used`, `acquisition_days`, `first_acquisition` and `last_acquisition`, each documented in its column comment. They are NULL for analyses that ran before coverage was recorded. The orchestrator's `get_job_status` returns the same block, with the place and the time window, and defaults to the latest analysis of the conversation.
- **The orchestrator must not invent causes.** Asked what an analysis shows or why it looks the way it does, it is told to answer only from `get_job_status` or `query_database` results, and to say that the data does not tell when they do not explain it. It must not offer causes the results do not state, such as satellite orbits, terrain, sensor faults or processing errors. This is a prompt rule (see [The deterministic boundary](architecture.md#the-deterministic-boundary)).

## Radiometry: from pixel values to reflectance

Every index (NDVI, NDWI, MNDWI, and through them `flood` and `lisa`) is computed from surface reflectance, a number from 0 to 1. The catalogues deliver integers (digital numbers, DN). How a DN becomes reflectance depends on the product, on its processing baseline and on what the provider did to the files. So the rule is decided per scene, never per band or per provider (`eo_brain/core/radiometry.py`).

### Why this changed

The algorithms used to divide integer bands by 10000 and to pass float bands through unchanged. After the cloud mask the bands are float, so in practice nothing was scaled. NDVI and the water indices are ratios, so dividing both bands by 10000 does not change them, and on Earth Search the results were right. They were right because Earth Search had already removed ESA's offset, and nothing checked that. On Planetary Computer, whose DNs still carry the offset, the same code gave a Casentino NDVI median of 0.490 instead of 0.847 (same scene, same pixels; table below).

### The rules and their sources

reflectance = DN × scale + offset, where DN is not nodata. DN 0 is nodata for every rule.

| Provider | Scenes | Reflectance | Checked on pixels |
|---|---|---|---|
| `element84-s2` (Earth Search `sentinel-2-l2a`) | processing baseline before 04.00 | DN / 10000 | yes (2021 product, below) |
| | baseline 04.00 or later, `earthsearch:boa_offset_applied` true | DN / 10000: Earth Search removed the offset | yes |
| | baseline 04.00 or later, flag false or missing | **not loaded** (below) | — |
| `planetary-s2` | baseline before 04.00 | DN / 10000 | no |
| | baseline 04.00 or later | (DN − 1000) / 10000 | yes |
| `copernicus-s2` | as `planetary-s2`, baseline from `processing:version` | | **no**: the assets need authentication |
| `element84-landsat` | Collection 2 Level-2 (`landsat:collection_number` 02, `landsat:correction` L2SP/L2SR) | DN × 0.0000275 − 0.2 | on Planetary Computer's copy of the product, not on Earth Search's (Requester Pays) |

- **Sentinel-2 L2A (ESA).** ESA's [Sentinel-2 product page](https://sentiwiki.copernicus.eu/web/s2-products) gives `L2A_SR = (L2A_DN + BOA_ADD_OFFSET) / QUANTIFICATION_VALUE` from processing baseline 04.00 (25 January 2022), with "DN=0 remains the NO_DATA value". The offset "will allow encoding negative surface reflectances that may occur over very dark surfaces" ([Sentinel Online, 2021](https://sentinels.copernicus.eu/-/copernicus-sentinel-2-major-products-upgrade-upcoming)). The value is −1000 and fixed at L2A ([ESA's Sentinel-2 technical manager on the STEP forum](https://forum.step.esa.int/t/info-introduction-of-additional-radiometric-offset-in-pb04-00-products/35431)). Planetary Computer serves ESA's DNs as they are, offset included ([its baseline-change notebook](https://github.com/microsoft/PlanetaryComputerExamples/blob/main/datasets/sentinel-2-l2a/baseline-change.ipynb)).
- **The baseline, not the date.** The baseline is read from the item: `s2:processing_baseline`, `processing:version` (Copernicus Data Space), or the `Nxxyy` field of the product name. Reprocessed products of old dates have baseline 05.xx. Earth Search has two products of tile 32TPP for 2021-07-07: `_0_` with baseline 03.01 and flag false, `_1_` with 05.00 and flag true. Their red medians are 865 and 878 DN, so the 05.00 copy is offset-free too.
- **Earth Search.** Earth Search removes the offset when it writes its COGs and says so per item with `earthsearch:boa_offset_applied` ([earth-search #9](https://github.com/Element84/earth-search/issues/9)). The flag is not reliable when false. [#66](https://github.com/Element84/earth-search/issues/66) shows two 2022 items with baseline 04.00 and the flag false: one still carries the offset, the other does not. #66 and [#71](https://github.com/Element84/earth-search/issues/71) report more flag-false items without the offset, from 2024 and 2025. So a false or missing flag does not say which rule applies.
- **The assets' `raster:bands` scale and offset are never used.** On Earth Search every asset says `scale 0.0001, offset -0.1`, whether or not the offset was removed. Applying it to scene `S2B_32TPP_20261029_0_L2A` (baseline 05.13, flag true) subtracts the offset twice: 99.6% of its clear red pixels are at or below DN 1000, and the NDVI median over a 10 m window moves from 0.807 to 0.999. Copernicus Data Space declares `raster:offset -0.1` on assets that do carry the offset; the rule gives the same result there, but from the baseline, not from that field.
- **Landsat.** [USGS](https://www.usgs.gov/faqs/how-do-i-use-scale-factor-landsat-level-2-science-products): Collection 2 Level-2 surface reflectance is DN × 0.0000275 − 0.2, fill 0, valid range 7273 to 43636.

### Where the conversion happens

1. `STACProvider.radiometry(item)` gives each scene's rule; the API leaves out the scenes whose rule cannot be determined, before scene selection.
2. `DataCube.load_items` groups the scenes by (solar day, rule). Scenes of one day are pasted into one time slice before any conversion, so they must share a rule. When they do, which is the normal case, the slices are exactly the old one-per-day slices; a day that mixes rules becomes one slice per rule. The load sets each band's data type and nodata explicitly, also where the catalogue declares none (Planetary Computer). Each slice's rule is attached to the data as coordinates along `time` (`radiometry_rule`, `_scale`, `_offset`, `_nodata`).
3. `Algorithm._to_reflectance`, used by every index, converts each acquisition before the composite. Nodata and cloud-masked pixels become NaN first, then (DN + offset / scale) × scale is computed in float32. The offset is applied in DN units (−1000), so the same scene gives the same reflectance whether its DNs carry the offset or not. Integer and float input are converted the same way. A band with no declared rule is refused, not scaled by a guess.

### Decisions

- **A scene whose rule is undetermined is refused, not loaded with a warning.** A wrong offset moves every reflectance by 0.1, which moves an NDVI median from 0.81 to 1.00. A median composite would carry that into the map with no visible trace, and a warning in the result would not show on the map. Refusing costs coverage, and coverage is measured and reported. The job's message says how many scenes were left out and why. If no scene is left, the job fails with the reason.
- **Non-positive reflectance is raised to one DN step (0.0001), not masked.** With the offset, DNs under 1000 give reflectance ≤ 0 over very dark surfaces such as water and deep shadow. Earth Search does the same when it removes the offset: where Planetary Computer has DN < 1000, Earth Search has DN 1. Masking these pixels would remove dark water from the water indices and from `flood`. Reflectance above 1 (cloud remnants, snow) is kept as it is.

### Recorded with every job

`result.radiometry` (returned by `GET /jobs/{job_id}`, next to `coverage`):

- `provider` and `quantity` (`surface reflectance (0-1)`);
- `rules`: for each rule used, its `scale`, `offset`, `nodata`, `description`, and how many `scenes` and `acquisition_slices` fell under it;
- `non_positive`: the policy above;
- `asset_scale_offset_used`: always `false`;
- `scenes_refused`, and `refused`: the first 20 refused scenes, with the reason.

The Casentino job below records one rule, `s2-l2a-offset-removed`, for 8 scenes in 8 slices, and no refused scene.

### Checked on pixels

Measured on 2026-11-27 with the API image (`docker run`, real catalogues; Planetary Computer asset URLs signed by the `planetary-computer` package). The `planetary-s2` mask keeps SCL classes 4 and 5 and `element84-s2` also keeps 6 (water), so the comparison uses pixels with class 4 or 5 in both.

| Check | Result |
|---|---|
| Earth Search vs Planetary Computer, scene S2B 32TPP 2026-10-29 (baseline 05.13), Casentino box, 10 m, through `DataCube.load_items` and the algorithms' conversion | 1,287,837 clear pixels on both, identical SCL. Planetary Computer DN = Earth Search DN + 1000 for 99.2% of red pixels; the rest are at or below 1000 at ESA and 1 at Earth Search. NDVI, NDWI and MNDWI are identical on 100% of the pixels (largest difference 0). NDVI median 0.847 on both; the old code gave 0.490 on Planetary Computer |
| The same at 60 m | means and medians agree within 0.0004, but single pixels differ: mean absolute NDVI difference 0.0067, 99th percentile 0.042. This is the providers' overviews, not radiometry (see "Resampling at 60 m") |
| Landsat 9 (LC09 192/030) vs Sentinel-2C (32TPP), both 2026-11-03, 13 minutes apart, Planetary Computer, 30 m, 40,300 pixels clear in both | median red 0.0353 vs 0.0346, NIR (Landsat band 5 vs Sentinel-2 B8A) 0.2936 vs 0.2940, NDVI 0.795 vs 0.794. Read as DN / 10000, the Landsat red median would be 0.856. Pixel-to-pixel agreement is poor (correlation 0.31 red, 0.10 NIR, 0.78 NDVI): the Sentinel-2 scene was 47% cloudy, and clouds and shadows move in 13 minutes. This confirms the scale and offset, not per-pixel agreement |

### The default did not move

The Casentino job (box `11.572, 43.509, 11.987, 43.878`, 2026-10-28 to 2026-11-27, 60 m, `element84-s2`) was run before and after the change on the same 27 catalogue items, through the pipeline function, without the database:

- NDVI, NDWI and MNDWI: the same 343,616 valid pixels; largest difference 1.2 × 10⁻⁷ (one float32 step), no pixel differs by more than 10⁻⁶;
- `flood` and `lisa`: identical, pixel for pixel;
- the coverage block and the job message: identical.

For `lisa`, one more fix was applied to the old code too before comparing. Without it, `lisa` failed on this job: computed in one `dask.compute` call with the coverage counts, its graph raised `Missing dependency ('truediv-…')` (Dask 2026.11). The pipeline now computes the result first, then the coverage counts, which read the mask band a second time.

### Resampling at 60 m

At 60 m, odc-stac reads each band from the coarsest overview that is still finer than the request, and then picks the nearest of its pixels. Its default resampling is nearest, so the 60 m grid takes one 40 m overview pixel per cell:

- for the 10 m bands, the 4× overview (40 m); on Earth Search it is the AVERAGE of 4 × 4 pixels;
- for the 20 m bands, the 2× overview (40 m);
- for SCL, its 40 m overview, built by MODE.

Each 60 m pixel therefore stands for 44% of its area. On Earth Search scene S2B 32TPP 2026-10-29, compared with the mean of the 10 m NDVI inside each 60 m cell (36,089 cells):

- there is no bias that matters: the mean difference is −0.0014, the mean NDVI 0.7944 at 60 m vs 0.7955 at 10 m, and the area with NDVI > 0.3, > 0.6 and > 0.8 is within 1 percentage point;
- single pixels are noisy: the mean absolute difference is 0.020 (95th percentile 0.070, 99th 0.137);
- the masks disagree on about 0.3% of cells each way. 111 cells pass at 60 m although less than half of their 10 m pixels were clear, and 124 are masked although more than half were.

The result also depends on how each provider built its overviews. Planetary Computer's are neither a block mean nor a single pixel: they are 9.5 DN from the 2 × 2 mean at the 2× level. That is why the two providers agree exactly at 10 m but not at 60 m.

A fix, not implemented: load at 20 m, where Earth Search's 2× overview is an exact 2 × 2 mean and SCL is native; mask and compute the index per acquisition there; then average 3 × 3 blocks to 60 m, keeping a cell only when most of it was clear. The cost is about 4 times more data read than at 60 m and 9 times more pixels in memory, with the area statistics unchanged within the figures above.

## Index values: how much green, how much water

An `ndvi`, `ndwi` or `mndwi` result is a continuous value per pixel, with no alert polygons. To make "how much of the area is green" answerable from stored rows, every completed continuous-index analysis also records how its values are spread (`eo_brain/core/distribution.py`).

- **What is stored.** The covered pixels are counted per value interval 0.01 wide over [-1, 1]: interval *k* holds `value_from <= value < value_to`, the last one (0.99 to 1.00) also holds 1, and a value outside [-1, 1] is counted in the first or last interval. Only intervals holding at least one pixel are stored, in the table `index_value_bins` (`job_id`, `bin_index`, `value_from`, `value_to`, `pixel_count`, `area_m2`), deleted with their job. A value within 5·10⁻⁷ of an edge counts from that edge, so a float32 value stored as 0.65 (0.64999998) is in the 0.65 interval.
- **The same pixels as the coverage.** The pixels counted are those `result.coverage` counts as covered: inside the requested box and with a value. Their number must equal `covered_px`; a mismatch is refused rather than stored. The pixel area comes from the result grid's own spacing, in metres (a grid whose CRS is not projected in metres is refused).
- **Mean, lowest and highest value.** `result.value_distribution` holds the pixel count, the pixel and total area, the interval width, and the minimum, maximum and mean value over the same pixels; `agent.analyses` reads them as `value_min`, `value_max` and `value_mean`. They do not come from `result.summary`, which is computed from the COG over the whole result grid, the margin outside the requested box included (see [Limitations](evals-and-limitations.md#limitations)).
- **Written with the completion, never at its expense.** The intervals are computed with numpy on the result layer the pipeline has already computed (no change to the Dask graph) and written in the transaction that marks the job completed. If the computation or the write fails (for example on a database created before the table existed), that part is rolled back and logged, the job still completes, and `result.value_distribution` holds the error.
- **Not recorded:** `flood` and `lisa` (class layers), and analyses that ran before this was added. They have no rows; no rows means no recorded distribution, never "no green" or "no water".

**What the data agent sees.** The view `agent.index_value_distribution` has one row per stored interval, with `area_ha`, `area_km2` and `pct_of_covered_area` (the share of the analysis's covered pixels, computed over all its intervals before any filter of the query). Its comment tells the model how to ask:

- at least *t*: `SUM(area_ha) ... WHERE value_from >= t`; below *t*: `value_to <= t`; from *a* to *b*: `value_from >= a AND value_to <= b`; the share of the covered area: `SUM(pct_of_covered_area)` with the same filter;
- thresholds resolve to 0.01, and the lower edge is inclusive, so "above 0" and "at least 0" are the same filter;
- the areas describe the covered part only: with `low_coverage` true, the answer carries `coverage_pct`;
- with the filter in `WHERE`, a sum is NULL both when no pixel reaches the threshold and when there is no distribution; `SUM(CASE WHEN value_from >= t THEN area_ha ELSE 0 END)` over this view is 0 in the first case and NULL only in the second.

**Thresholds are conventions, not measurements.** None is built into the data: the model picks one per question. When the user names none, the view comment gives the defaults:

- NDVI 0.65 for dense green vegetation. **This is a choice of this app, not a standard value.**
- NDWI 0 and MNDWI 0 for open water, the usual reading of the two indices, which separates water (positive values) from soil and vegetation: NDWI from McFeeters (1996), MNDWI from Xu (2006), references below.

Two prompt rules make the threshold visible: the data agent returns the threshold it filtered on as a column (`SELECT 0.65 AS threshold, ...`), and the orchestrator states it with the figure, saying when it is the app's default, and says that a NULL area is no figure rather than zero. Neither is enforced by code (see [The deterministic boundary](architecture.md#the-deterministic-boundary)). The gold queries of the SQL suite return the threshold column, so the strict score counts an answer without it as wrong.

References (bibliographic data checked on Crossref on 2026-11-27; the full texts are paywalled and were not read for this page):

- S. K. McFeeters (1996). The use of the Normalized Difference Water Index (NDWI) in the delineation of open water features. *International Journal of Remote Sensing* 17(7), 1425–1432. <https://doi.org/10.1080/01431169608948714>
- H. Xu (2006). Modification of normalised difference water index (NDWI) to enhance open water features in remotely sensed imagery. *International Journal of Remote Sensing* 27(14), 3025–3033. <https://doi.org/10.1080/01431160600589179>

## Flood and LISA: zones and areas

A `flood` or `lisa` result is a class per pixel: a severity from 0 to 3 and, for LISA, a Moran quadrant. Two figures are stored for it, and they answer different questions: how many zones were mapped, and how much area each class covers.

- **Zones** (table `alert_features`; views `agent.alert_areas` and `agent.analysis_severity_summary`) are the alert polygons on the map. A zone is a patch of 4-connected pixels of one severity and, for LISA, one quadrant, inside the requested box, of at least 4 pixels (`MIN_ZONE_PIXELS` in `eo_brain/api/main.py`). For LISA the vectoriser (`eo_brain/algorithms/vectorize.py`) labels each pixel with its severity and quadrant together. A patch holding both high (HL) and low (LH) outliers therefore becomes one zone per quadrant, and every zone has the quadrant of all its pixels. LISA gives a severity to outliers only (`OUTLIER_QUADRANTS`), so every LISA zone is HL or LH, and the vectoriser refuses a LISA raster without its quadrants.
- **What the zones leave out is recorded.** `result.vector_stats` holds the minimum zone size (`min_zone_pixels`, `min_zone_area_m2`), the number and area of the smaller patches (`skipped_small`, `skipped_small_area_m2`), and whether the limit of 50,000 zones stopped the mapping (`max_features_reached`). `agent.analyses` reads them as `min_zone_pixels`, `min_zone_area_m2`, `small_patches_left_out`, `small_patches_area_ha` and `zone_limit_reached`.
- **Class areas** (table `severity_class_areas`, view `agent.severity_areas`, computed by `eo_brain/core/severity_areas.py`) count every covered pixel once, in its class. The `flood` classes are severities 0 to 3. The `lisa` classes are severity 0 with each quadrant 0 to 4 (0: not classified, because not vegetated or with no vegetated pixel around it), and severities 1 to 3 with HL or LH. Every class has a row, also when it is empty, so a sum over an empty class is 0, and a sum is NULL only when the analysis has no recorded areas. The table's checks refuse any other class, and its foreign key on the job's id and algorithm refuses a row for a job of another algorithm.
- **The same pixels as the coverage.** The pixels counted are those `result.coverage` counts as covered, and their number must equal `covered_px`; a mismatch is refused rather than stored. `result.severity_areas` holds the pixel count per severity and, for LISA, the number of vegetated (classified) pixels. Zones and class areas describe the same pixels, so for every class the area of its zones plus the area of its small patches equals the class area. The pipeline test checks this on a synthetic cube, and the seed is built to satisfy it.
- **Written with the completion, never at its expense.** As with the index intervals, the counts are plain numpy on the computed result, written in the transaction that completes the job, in a savepoint. If they fail, the job still completes and `result.severity_areas` holds the error.
- **Not recorded:** analyses that completed before this was added. They have no class rows and no zone size: "not available", never 0. Their LISA zones have no quadrant, and their zones may reach into the margin of the result grid outside the requested box.

**What changes for the zones.** Before, LISA zones carried no quadrant, because the pipeline called the vectoriser without the quadrant raster. Zones were mapped over the whole result grid, the margin outside the requested box included. Patches under 4 pixels were dropped without a count. The number of zones of an analysis changes too. A LISA patch holding both quadrants is split, and a split part can fall under the minimum size. Zones in the margin are no longer mapped, and zones across the box edge are cut at it. On the synthetic cube of `tests/test_pipeline_severity_areas.py` (69 × 65 pixels at 20 m, random reflectances), `flood` went from 31 zones to 24, and `lisa` from 6 to 5; 3 of the 6 earlier LISA zones held both quadrants. Real analyses were not re-run.

**What the data agent sees.** `agent.severity_areas` has one row per class, with `severity_label` (`none`, `watch`, `suspect`, `alert`), `quadrant_label` (`HL`, `LH`, for the anomaly classes only), `area_ha`, `area_km2`, `pct_of_covered_area`, and for LISA `vegetated` and `pct_of_vegetated_area`. The vegetated pixels are those LISA classified: NDVI of at least 0.3, with vegetated pixels around them. The LISA rows of severity 0 are grouped into vegetated and not. The comment sends areas and shares here, and zone counts to `agent.alert_areas` and `agent.analysis_severity_summary`. Two prompt rules go with it. The data agent returns `min_zone_area_m2` and `small_patches_left_out` with any number of zones. The orchestrator states a zone count with the minimum size and the patches left out, says that a NULL figure is not available, and calls flood water "water detected". Neither rule is enforced by code; the gold queries of the SQL suite return those columns.

**A zone count and a class area are stated apart.** They describe the same result but are not the same quantity, and a reply that joins them is wrong even when every number in it is right. This was observed live on 2026-11-27, on a LISA analysis around Fiesole, with the question "How many anomalies were detected in that analysis, and what share of the area do they cover?". The reply said "a total of 534 anomaly zones (of at least 1,600 m²) were mapped, covering 394.28 hectares (approx. 4.20% of the covered area)", and its list per severity read "Watch: 263 zones | 199.08 ha". The 394.28 ha are the area of the anomaly classes in `agent.severity_areas`, which includes the 4,751 patches too small to be zones; the 534 zones alone cover 143.44 ha. Two more prompt rules now go with the views:

- The data agent (rule 10) names its columns after what they measure: `mapped_zones` for a zone count, a name ending in `_incl_small_patches` for an area or share of `agent.severity_areas`, and `mapped_zones_area_ha` for an area summed over zones. The comments of `agent.severity_areas` and of the zone columns of `agent.analyses` say the same: the class area is more than its mapped zones cover, and the small patches are left out of the zone count only.
- The orchestrator (rule 16) states the hectares and the share as the area of the anomalies or of the water, small patches included, with the zones as a separate count, also in a list per severity. It says that zones cover an area only for a column the rows give as theirs.

Neither is enforced by code, and no eval scores column names. The `answers` suite checks that a reply states the right figures, not how it words them.

**`flood` measures water seen in the period, not a flood.** Its severity comes from the highest water index of each pixel over the window (MNDWI, or NDWI when the scenes have no SWIR band): watch above 0, suspect above 0.2, alert above 0.35 (`FloodConfig`). Sea, lakes and rivers count as water, and there is no baseline period to compare with. The view comment and the orchestrator's rule say so; the analysis itself is unchanged (see [Limitations](evals-and-limitations.md#limitations)).
