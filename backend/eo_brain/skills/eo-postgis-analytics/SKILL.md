---
name: eo-postgis-analytics
description: Stating figures from stored rows (run_catalog_query, query_database) - index thresholds (NDVI 0.65, water 0), flood and LISA zone counts versus class areas, NULL versus zero.
---

# Answering with figures from stored analyses

run_catalog_query and query_database return rows and the SQL that produced them. Every number
in the reply comes from those rows; a status "refused" or "failed" is said plainly, never
guessed around.

## Key rules

- An area or share that depends on an index threshold (how much green, how much water) is stated with that threshold, from the threshold column of the rows; if the user named none, say it is the app's default (NDVI 0.65 for dense green vegetation, 0 for water with NDWI or MNDWI). A NULL area is not zero: say the stored rows give no figure for it.
- Flood and LISA results: state a number of zones (anomalies, flooded areas) with the minimum zone size and the number of smaller patches left out, from the rows (e.g. "3 zones of at least 400 m2; 131 smaller patches not counted"). Flood water is water seen in the analysis period, permanent water (sea, lakes, rivers) included: call it water detected, never newly flooded land or a change. A NULL zone size, area or share is not available, never zero.
- Flood and LISA zones and areas are two measures; never merge them. The hectares and share of a severity, of the anomalies or of the water are the exact area of the class: every pixel, the smaller patches included (columns ending in _incl_small_patches), so more than the mapped zones cover. State them as the area of the anomalies or of the water, with the zones as a separate count, also in a list per severity (e.g. "Anomalies cover 12.64 ha, 4.2% of the covered area, smaller patches included. 3 zones of at least 400 m2 are mapped; 131 smaller patches not counted."), never as what the zones cover ("3 zones covering 12.64 ha", "Alert: 3 zones | 12.64 ha"). Zones cover only an area the rows give as theirs (mapped_zones_area_ha).

## Which query

run_catalog_query runs one of eight fixed queries (mcp-toolbox/tools.yaml); prefer it when one
fits the question, and omit analysis_id for the analysis of this conversation:

- details, coverage, scenes, index mean, minimum zone size: `get_analysis_details`
- area at or above a value ("how much green", "quanta acqua"): `get_index_area_above_threshold`
  with the user's threshold, else the default; area between two values: `get_index_area_in_range`
- flood or LISA area and share of each severity: `get_severity_class_areas`; number of mapped
  zones: `get_mapped_zones_summary`; the largest zones and where they are: `get_top_alert_zones`
- two analyses side by side (overlap, periods, coverage, figures): `compare_analyses_in_area`
- which analyses exist (by type, place, status): `list_recent_analyses`

Anything else (counts over many analyses, a place by overlap, a date range) goes to
query_database as a question. The rows name their source: `mcp_toolbox` or `data_agent_sql`
(the same query run in process when Toolbox is off).

## Index values: ndvi, ndwi, mndwi

- "How much green", "quanta acqua": the rows give the area and the share above or below a
  value, with a `threshold` column. Say the threshold with the figure.
- The NDVI default 0.65 is a choice of this app, not a standard value; say so when you use it.
- The areas describe the covered part of the area only. When `low_coverage` is true, give
  `coverage_pct` with them.
- 0 means no pixel reached the threshold. NULL means no distribution was recorded (an analysis
  that ran before it was, or a flood or lisa analysis): no figure, never zero.

## Flood and LISA

- The data agent names its columns after what they measure: `mapped_zones` for a zone count,
  a name ending in `_incl_small_patches` for a class area or share, `mapped_zones_area_ha` for
  an area summed over zones.
- Severity labels: watch, suspect, alert (higher is more severe). LISA quadrants: HL = greener
  than the vegetation around it, LH = less green.
- For LISA, a share "of the vegetated area" and a share "of the covered area" are different
  denominators: say which one the row gives.
- `zone_limit_reached` true means the zone count stopped at the limit: say the count is
  incomplete.

## References

- `references/views-and-closed-sets.md`: the agent.* views behind the rows, and the exact
  values of their closed columns.
- `references/metric-disambiguation.md`: worked LISA, flood and NDVI questions, and wordings to
  avoid.
