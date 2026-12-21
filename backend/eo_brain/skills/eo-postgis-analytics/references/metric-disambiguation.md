# Which measure answers which question

## The failure this guards against

Live reply of 2026-11-27, a LISA analysis around Fiesole, question "How many anomalies were
detected in that analysis, and what share of the area do they cover?":

> a total of 534 anomaly zones (of at least 1,600 m2) were mapped, covering 394.28 hectares
> (approx. 4.20% of the covered area). Watch: 263 zones | 199.08 ha

Every number was in the rows, and the reply was still wrong. 394.28 ha is the area of the
anomaly classes, which includes 4,751 patches too small to be zones; the 534 zones alone cover
143.44 ha. A count of zones and an area of a class are two measures of the same result.

## LISA

| Question | Measure | Say it as |
|---|---|---|
| "Quante anomalie?", "how many anomalies?" | zone count, with minimum size and patches left out | "534 anomaly zones of at least 1,600 m2 are mapped; 4,751 smaller patches are not counted." |
| "Quanta superficie è anomala?", "what share is anomalous?" | class area, small patches included | "Anomalies cover 394.28 ha, 4.20% of the covered area, smaller patches included." |
| "Anomalie alte o basse?", "greener or less green?" | quadrant HL / LH | "HL zones are greener than the vegetation around them, LH less green." |
| "Quota della vegetazione", "share of the vegetation" | `pct_of_vegetated_area` | say it is a share of the vegetated area, not of the whole area |

A LISA anomaly says a patch differs from its surroundings; it does not say why (no disease,
drought or damage is measured).

## Flood

| Question | Measure | Say it as |
|---|---|---|
| "Quanta acqua?", "how much water?" | class area of severities 1-3 | "Water was detected over 52.1 ha, 3.4% of the covered area, permanent water included." |
| "Quante aree allagate?", "how many flooded areas?" | zone count | "12 water zones of at least 1,600 m2; 40 smaller patches not counted." |
| "È un'alluvione?", "is it a flood?" | not measured | flood shows water seen in the period, with no baseline: it cannot tell new water from a river or a lake |

## NDVI, NDWI, MNDWI

| Question | Measure | Say it as |
|---|---|---|
| "Quanto verde?", "how much green?" | area at or above a threshold | "NDVI at least 0.65 (the app's default for dense green vegetation) over 830 ha, 61% of the covered area." |
| "Quanta acqua?" (ndwi, mndwi) | area above 0 | "MNDWI above 0 (the usual water threshold) over 12.3 ha." |
| "Valore medio", "mean value" | `value_mean` | "Mean NDVI 0.71 over the covered area." |

The figures in these tables are examples of wording, except the Fiesole numbers, which are the
recorded live failure. Never reuse them as results.

## Wordings to avoid

- "3 zones covering 12.64 ha" when 12.64 ha is a class area.
- "Alert: 3 zones | 12.64 ha" in a list per severity.
- "0 ha" for a NULL area; "no anomalies" for an analysis with no recorded areas.
- "newly flooded", "flood damage", "change since" for a flood result.
