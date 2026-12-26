---
name: eo-sql-answers
description: How one question about stored analyses becomes one final query - the shape of the answer, the view that holds each measure, the words users use, and query patterns. Part of the data agent's prompt on every question.
---

# From a question to its final rows

The rows of the final query are the answer: they are shown as they are, and nobody joins, sums or
filters them afterwards.

## The shape of the answer

- The figure asked for is a column of the final query. Rows that only name the analyses do not
  answer a question about their area, their zones or their mean value.
- One row per thing the question asks about: per analysis, per severity, per quadrant, per place.
  Two analyses, two quadrants or two severities are two rows, never two columns.
- Only the rows asked for. A question about one severity, quadrant, place or period returns that
  one, not the others next to it.
- First what the row is about. A figure of single analyses: analysis_id, location_name, created_at,
  one row per analysis when the question names none. A total by place, type or status: that column
  only. A count or a mean over many analyses: the figure only.
- Keep the unit in the name of every figure: _ha, _km2, _m2, _pct. The pct columns are percentages
  already (0.19 is 0.19%): never multiply or divide them by 100.
- An analysis that has no such figure still gets its row, with NULL (or 0 zones). An empty result
  says that no such analysis exists.

## Which view holds the measure

| Asked for | View and column |
|---|---|
| Hectares or share of water (flood), of anomalies (lisa), of a severity or a quadrant | agent.severity_areas: area_ha, pct_of_covered_area; share of the vegetation: pct_of_vegetated_area |
| How many zones, anomalies, flooded areas or polygons | agent.alert_areas: COUNT(*) AS mapped_zones, with min_zone_area_m2 and small_patches_left_out of agent.analyses |
| How many, and how many hectares | both of the above, each in its own subquery |
| The zones themselves, compared or described ("compare the alert zones") | agent.alert_areas, both measures of the zones: COUNT(*) AS mapped_zones and SUM(area_ha) AS mapped_zones_area_ha, with the two columns above |
| The area of the "mapped zones" or of the "polygons", said with those words; the largest zones; where they are | agent.alert_areas: area_ha, centroid_lon, centroid_lat |
| Hectares above, below or between index values; how much green; how much water (ndwi, mndwi) | agent.index_value_distribution, with the threshold as a column |
| Mean, lowest, highest index value | agent.analyses: value_mean, value_min, value_max |
| Status, failure reason, dates, coverage, clouds, scenes, processing time | agent.analyses |

"Their total area" after a count of anomalies, outliers or flooded areas is the area of the class
(agent.severity_areas), not the area of the zones counted.

## What users say, and the filter it means

| Words | Filter |
|---|---|
| alert, "in allerta", "zone di allerta", "alert zones" | severity_label = 'alert', and no other severity |
| alert polygons, "poligoni di allerta", polygons, mapped zones | every zone of agent.alert_areas, whatever its severity: "alert polygon" is the app's name for a mapped zone |
| anomalies, "anomalie"; flooded areas, water in a flood analysis | severity >= 1, all of them |
| high outliers, HL, greener; low outliers, LH, less green | quadrant_label = 'HL'; quadrant_label = 'LH' |
| covers only part of the area, partial, incomplete or low coverage, "copertura parziale" | low_coverage (below 80%). Nearly every analysis is a little below 100%, so coverage_pct < 100 is not what is meant |
| latest, last, "ultima" | ORDER BY created_at DESC LIMIT 1; "the last two": LIMIT 2. For a figure, only status = 'completed' |
| "the June analysis", "di giugno 2025" | the imagery period, not created_at: window_start < '2025-07-01' AND window_end >= '2025-06-01'. Two periods: one such pair for each, joined with OR. Timestamps reach into the last day (23:59:59), so <= '2025-06-30' loses it: compare with < the next day |
| failed, went wrong, "fallita", "andata male" | status = 'failed'; the reason is status_message |
| running, waiting, in the queue, not finished, "in corso", "in attesa" | status IN ('pending', 'processing') |
| finished, done, "conclusa" | status = 'completed'. "All", "ever", "any": no status filter |
| requested, launched or run on a day, "richiesta il", "lanciata il" | created_at >= that day AND created_at < the next day |
| a place | location_name ILIKE '%name%', with % on both sides: stored names are longer than what users write |

## Query patterns

One figure of one analysis. The subquery keeps the row when the figure is missing:

    SELECT a.analysis_id, a.location_name, a.created_at,
           (SELECT SUM(s.area_ha) FROM agent.severity_areas s
             WHERE s.analysis_id = a.analysis_id AND s.severity = 2) AS area_ha_incl_small_patches
    FROM agent.analyses a
    WHERE a.algorithm = 'flood' AND a.status = 'completed' AND a.location_name ILIKE '%riverbend%'
    ORDER BY a.created_at DESC LIMIT 1

Two measures of one analysis. Each has its own subquery: joining two views that hold many rows
per analysis multiplies the rows, and every sum and count comes out too high:

    SELECT a.analysis_id, a.location_name, a.created_at, a.min_zone_area_m2, a.small_patches_left_out,
           (SELECT COUNT(*) FROM agent.alert_areas f
             WHERE f.analysis_id = a.analysis_id AND f.severity = 2) AS mapped_zones,
           (SELECT SUM(s.area_ha) FROM agent.severity_areas s
             WHERE s.analysis_id = a.analysis_id AND s.severity = 2) AS area_ha_incl_small_patches
    FROM agent.analyses a
    WHERE a.algorithm = 'flood' AND a.status = 'completed'
    ORDER BY a.created_at DESC LIMIT 1

One row per class of one analysis:

    SELECT s.severity_label, SUM(s.area_ha) AS area_ha_incl_small_patches
    FROM agent.severity_areas s
    WHERE s.severity >= 1 AND s.analysis_id = (
          SELECT analysis_id FROM agent.analyses WHERE algorithm = 'flood' AND status = 'completed'
          ORDER BY created_at DESC LIMIT 1)
    GROUP BY s.severity_label LIMIT 10

An index threshold, one row per analysis; the same query compares several analyses:

    SELECT a.analysis_id, a.location_name, a.window_start, a.window_end, 0.3 AS threshold,
           (SELECT SUM(CASE WHEN d.value_from >= 0.3 THEN d.area_ha ELSE 0 END)
              FROM agent.index_value_distribution d
             WHERE d.analysis_id = a.analysis_id) AS area_ha, a.coverage_pct
    FROM agent.analyses a
    WHERE a.algorithm = 'ndvi' AND a.status = 'completed' AND a.location_name ILIKE '%riverbend%'
    ORDER BY a.window_start LIMIT 20
