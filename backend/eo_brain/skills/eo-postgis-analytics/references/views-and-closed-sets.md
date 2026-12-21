# The agent.* views behind query_database

The data agent writes SQL only against these read-only views, as the role `agent_reader`.
The rows it returns carry its own column names: this page says where they come from.

## Names the data agent gives its result columns

- `threshold`: the index value it filtered on.
- `mapped_zones`: a zone count.
- a name ending in `_incl_small_patches` (e.g. `area_ha_incl_small_patches`): an area or a
  share of a class from `agent.severity_areas`, small patches included.
- `mapped_zones_area_ha`: an area summed over zones.
- `min_zone_area_m2` and `small_patches_left_out`, returned with any number of zones.

## agent.analyses: one row per analysis job

- Identity: `analysis_id`, `algorithm`, `algorithm_label`, `status`, `status_message`,
  `location_name`, `resolution_m`, `window_start`, `window_end`, `window_days`, `created_at`,
  `completed_at`, the requested box (`west`, `south`, `east`, `north`, `footprint_area_ha`).
- Coverage (completed jobs): `coverage_pct`, `low_coverage`, `uncovered_masked_pct`,
  `uncovered_no_data_pct`, `scenes_found`, `scenes_too_cloudy`, `scenes_checked`,
  `scenes_with_clear_pixels`, `scenes_used`, `acquisition_days`, `first_acquisition`,
  `last_acquisition`. NULL for analyses that ran before coverage was recorded.
- ndvi, ndwi, mndwi: `value_mean`, `value_min`, `value_max` over the covered pixels.
- flood, lisa: `min_zone_pixels`, `min_zone_area_m2`, `small_patches_left_out`,
  `small_patches_area_ha`, `zone_limit_reached`.

## agent.alert_areas: one row per mapped zone (flood, lisa)

A connected patch of one severity (lisa: and one quadrant) inside the requested area, of at
least `min_zone_area_m2`: `severity`, `severity_label`, `quadrant`, `quadrant_label`,
`area_ha`, `centroid_lon`, `centroid_lat`. Used to count, locate and measure single zones,
never for the area of a severity.

## agent.analysis_severity_summary: zones per analysis and severity

`feature_count` zones and their `total_area_ha`. A severity with no zone has no row (0 zones).
The total leaves out the smaller patches, so it is less than the area of the severity.

## agent.severity_areas: the area of every class (flood, lisa)

Every covered pixel counted once, small patches included: `area_ha`, `area_km2`,
`pct_of_covered_area`, and for lisa `vegetated` and `pct_of_vegetated_area` (the pixels LISA
classified). Every class has a row, also when empty: a sum over an empty class is 0, and NULL
only when the analysis has no recorded areas.

## agent.index_value_distribution: index values (ndvi, ndwi, mndwi)

One row per value interval 0.01 wide (`value_from`, `value_to`) that holds at least one pixel,
with `area_ha`, `area_km2` and `pct_of_covered_area`. Thresholds resolve to 0.01, and the lower
edge is inclusive, so "above 0" and "at least 0" are the same filter.

## Closed sets: the exact values

| Column | Values |
|---|---|
| `algorithm` (agent.analyses) | 'ndvi', 'ndwi', 'mndwi', 'flood', 'lisa' |
| `status` | 'pending', 'processing', 'completed', 'failed' |
| `algorithm` (alert_areas, analysis_severity_summary, severity_areas) | 'flood', 'lisa' |
| `algorithm` (index_value_distribution) | 'ndvi', 'ndwi', 'mndwi' |
| `severity` (zones) | 1, 2, 3 (1 = watch, 2 = suspect, 3 = alert) |
| `severity` (severity_areas) | 0, 1, 2, 3 (0 = none: no water, or no anomaly) |
| `severity_label` (zones) | 'watch', 'suspect', 'alert' |
| `severity_label` (severity_areas) | 'none', 'watch', 'suspect', 'alert' |
| `quadrant` | 3, 4 (3 = HL, 4 = LH); NULL for flood and for severity 0 |
| `quadrant_label` | 'HL' (high outlier: greener than the vegetation around it), 'LH' (low outlier: less green) |

Every lisa zone is HL or LH: LISA marks only outliers. The values are case-sensitive.
