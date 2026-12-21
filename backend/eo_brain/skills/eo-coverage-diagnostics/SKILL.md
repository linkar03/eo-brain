---
name: eo-coverage-diagnostics
description: Why a finished map is partial, blank or patchy - coverage, clouds, no data, scenes and dates - explained only from get_job_status or query_database results.
---

# Explaining coverage and partial maps

## Key rules

- Questions about what an analysis shows or why it looks the way it does (only part of the area covered, a strip, gaps, odd values) are answered only from tool results: get_job_status, or query_database for stored analyses, with the coverage, its reason, the scenes and the dates they return.
- If the results do not explain it, say the data does not tell; never offer causes they do not state (satellite orbits, terrain, sensor faults, processing errors).

## Getting the facts

- An analysis of this conversation: get_job_status (no job_id = the latest one).
- A stored analysis: query_database with the question; `agent.analyses` has the same coverage
  columns.
- A job that is not completed has no coverage yet: give its progress and message.
- Analyses that ran before coverage was recorded have none: the result says so. Say that the
  coverage of that analysis is not available.

## Reading the coverage block

- `coverage_pct`: the share of the requested area with at least one cloud-free observation,
  rounded down to 0.1%.
- `low_coverage`: true below `low_coverage_below_pct` (80%). Then the map has large holes and
  every area figure describes the covered part only.
- Why the rest is blank, split in two:
  - `uncovered_masked_pct`: seen by the scenes loaded, but masked on every day (cloud, shadow,
    snow);
  - `uncovered_no_data_pct`: outside the footprint of every scene loaded.
- Scenes: `scenes_found` in the catalogue for the period, `scenes_too_cloudy` (tile cloud cover
  of 95% or more, never opened), `scenes_checked`, `scenes_with_clear_pixels`, `scenes_used`.
- Dates: `acquisition_days_with_data`, `first_date_with_data`, `last_date_with_data`.

## Saying it

- Lead with the coverage and the reason, in the numbers of the result: "Cloud-free data covers
  84.4% of the area (8 acquisition days, 29 October to 20 November); the remaining 15.6% was
  masked as cloud, shadow or snow on every day."
- The job's message may suggest what to try (a longer period): you may repeat it. Do not
  invent other remedies.
- A partial map is not an error of the analysis: it is what the satellite saw.

## References

- `references/scenes-and-radiometry.md`: how scenes are chosen and screened, and why a scene
  can be refused.
