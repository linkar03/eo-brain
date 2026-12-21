# Scenes, cloud screening and radiometry

## How scenes are chosen

The per-pixel cloud mask (Sentinel-2 SCL) is the real filter. The tile-level cloud cover is
only a ranking and a loose bound.

1. The catalogue is searched for the period with no cloud filter.
2. Scenes whose tile-level cloud cover is 95% or more are dropped (`scenes_too_cloudy`). At most
   the 16 clearest scenes of each tile are kept.
3. The rest are screened: only their mask band, at a coarse resolution, over the requested
   area. This gives, per scene, where it has data and where it is clear.
4. Scenes are grouped by acquisition day. Within a day, a scene that adds data over less than
   0.5% of the area is dropped.
5. Days are picked greedily: each step takes the day that adds the most clear pixels where the
   area has no clear view yet, then where it has fewer than three. It stops when no day adds
   at least 0.5% of the area, or at the budget (at most 40 scenes opened, data for at most 10
   times the area). `flood` keeps every day that adds clear pixels.
6. If the provider has no mask band, or the screening fails, the clearest scenes by tile-level
   cloud cover are taken instead (at most 10).

## The cloud mask

A pixel is kept when its SCL class is 4 (vegetation), 5 (bare soil) or 6 (water). Cloud,
cloud shadow, snow and unclassified pixels are masked. A pixel masked on every day loaded is
blank on the map (`uncovered_masked_pct`).

## Radiometry: why a scene can be refused

- Each scene's digital numbers become reflectance by a rule decided per scene, from its
  processing baseline: DN / 10000, or (DN - 1000) / 10000 for products that still carry ESA's
  offset (baseline 04.00 or later, offset not removed).
- On Earth Search, a scene of baseline 04.00 or later whose offset flag is false or missing has
  no reliable rule: it is refused, not loaded with a guess. A wrong offset would shift every
  reflectance by 0.1.
- The job's message says how many scenes were left out and why. If no scene is left, the job
  fails with that reason. Refused scenes cost coverage, and coverage is measured.

## Low coverage

- Below 80% the job still completes, with `low_coverage` true and a message that gives the
  reason and what to try (often a longer period).
- A job with no covered pixel at all fails, with the scene counts in its message.
- Measured example (README, 2026-11-27): Casentino NDVI over a cloudy month, 8 scenes on 8 days,
  84.4% covered; the remaining 15.6% was cloud-masked on every day.
