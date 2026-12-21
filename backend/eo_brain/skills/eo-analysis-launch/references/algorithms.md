# The five analyses

Every index is computed from surface reflectance (0 to 1), per acquisition, after the
per-pixel cloud mask, then composited over the period.

| Analysis | Index | Bands (asset names) | Composite | Result |
|---|---|---|---|---|
| `ndvi` | (NIR - Red) / (NIR + Red) | red, nir | median | continuous value per pixel, -1 to 1 |
| `ndwi` | (Green - NIR) / (Green + NIR), McFeeters 1996 | green, nir | median | continuous value per pixel |
| `mndwi` | (Green - SWIR1) / (Green + SWIR1), Xu 2006 | green, swir16 | median | continuous value per pixel |
| `flood` | highest MNDWI of each pixel over the period (NDWI when the scenes have no SWIR band) | green, nir, swir16 | maximum | severity class per pixel, plus zones |
| `lisa` | Local Moran's I on NDVI (Anselin 1995) | red, nir | median NDVI | severity and Moran quadrant per pixel, plus zones |

## Continuous indices: ndvi, ndwi, mndwi

- Higher NDVI means denser, greener vegetation. The app's default for "dense green vegetation"
  is NDVI 0.65: a choice of this app, not a standard value.
- NDWI and MNDWI separate open water (positive values) from soil and vegetation: the usual
  threshold is 0. MNDWI uses shortwave infrared and separates water from built-up land better.
- Every completed analysis stores how its values are spread over the covered area, in intervals
  0.01 wide, so "how much area is above a value" is answered by query_database.

## flood

- Severity from the highest water index of each pixel over the period: watch above 0,
  suspect above 0.2, alert above 0.35.
- It measures water seen in the period: sea, lakes and rivers count as water, and there is no
  baseline period to compare with. It is not a measure of newly flooded land or of a change.
- The composite keeps every acquisition day that adds clear pixels, because the one day the
  water was visible matters.

## lisa

- Only vegetated pixels take part: NDVI of at least 0.3 (the bio gate). Bare soil, water and
  built-up land are neither outliers nor part of a vegetated pixel's surroundings.
- Each pixel's NDVI is compared with the vegetation around it, within about 150 m (at least
  3 pixels). Only spatial outliers get a severity:
  - HL, high outlier: greener than the vegetation around it;
  - LH, low outlier: less green than the vegetation around it.
- Severity from the size of the deviation (absolute z-score): watch from 0.8, suspect from 1.0,
  alert from 1.5.
- A LISA anomaly is unusual relative to its surroundings. The analysis does not say why.

## Zones (flood and lisa)

- A zone is a patch of 4-connected pixels of one severity (lisa: and one quadrant) inside the
  requested area, of at least 4 pixels. Smaller patches are not mapped as zones but their area
  is counted in the class areas.
- At most 50,000 zones are mapped per analysis (`zone_limit_reached`).

## Resolution

Code picks the pixel size from the area: up to 50 km2 10 m, up to 200 km2 20 m, up to 600 km2
30 m, up to 2,500 km2 60 m, larger areas 100 m.
