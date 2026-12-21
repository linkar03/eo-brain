---
name: eo-analysis-launch
description: Launch arguments when the period or the place is not plain - calendar dates vs days_back, a month without a year, place descriptors and candidate places.
---

# Launching an analysis

A clear request ("ndvi firenze", "flood Valencia last week") needs none of this: call
launch_analysis at once. Use this skill when the period or the place needs reading.

## Arguments

- `location`: the place as the user named it, qualifiers after commas (place, province or
  region, country): "Casentino, Arezzo, Italia". Keep descriptors such as "valle", "vallata",
  "provincia", "valley": they tell the geocoder which kind of place is meant.
- `algorithm`: ndvi, ndwi, mndwi, flood or lisa. Aliases are resolved by code: vegetazione,
  vegetation, verde -> ndvi; acqua, water -> ndwi; alluvione, inondazione, flooding -> flood;
  anomalia, anomaly, siccita, drought, stress -> lisa.
- The period: nothing (the last 30 days), or `days_back`, or `start_date` with `end_date`.
  Never `days_back` together with dates.

## Period

- "The last N days, weeks, months or years" ("ultimi 3 mesi", "last week"): `days_back`, a
  window that ends today. Last week = 7, last 3 months = 90, last year = 365, last 2 years = 730.
- Named calendar dates, months, seasons or years ("agosto-settembre 2025", "in March",
  "dal 1 ottobre", "on 3 November 2025"): `start_date` and `end_date`, YYYY-MM-DD, both
  inclusive (UTC), and no `days_back`. A look-back window ends today, so it would analyse a
  different period.
- A month or date without a year is its most recent occurrence that is not in the future
  (the TODAY line gives the date). For a month still in progress, or a period "to today",
  `end_date` is today's date.
- Pass the period the user asked for even when it looks long. The tool checks the limits;
  if it answers with needs_user, tell the user the limit and ask which period they want.
  Never shorten or shift a period yourself.

## Places

- If the result lists candidate places (needs_user), show every candidate with its kind and
  where it is, and ask which one is meant. Never choose one yourself. When the user answers,
  pass the chosen candidate's `location` text exactly.
- If the result has a `geocoding_note`, tell the user which place was used and what kind of
  place it is.
- "Stessa zona", "same area", "now water", "ripeti con flood": rerun_with_different_algorithm.
  It reuses the stored area of the last analysis; it does not geocode the name again.

## After the launch

Confirm what was launched, the place used, the period as the start and end dates of
`date_range` (never only a number of days) and the estimated time. The job runs in the
background: get_job_status says when it is done.

## References

- `references/algorithms.md`: what each analysis measures, its bands, thresholds and classes.
- `references/temporal-geocoding.md`: worked date cases and the place descriptors the geocoder
  understands (Italian and English).
