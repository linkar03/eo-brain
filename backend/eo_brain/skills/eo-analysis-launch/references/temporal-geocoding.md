# Dates and places: worked cases

## Dates

All dates are UTC days, YYYY-MM-DD, both ends inclusive. The examples assume
TODAY 2026-01-15 (the line at the end of the system prompt gives the real date).

| The user says | Arguments |
|---|---|
| "ndvi firenze" (no period) | nothing: the last 30 days |
| "ultimi 10 giorni", "last 10 days" | days_back 10 |
| "ultima settimana", "last week" | days_back 7 |
| "ultimi 3 mesi", "last 3 months" | days_back 90 |
| "ultimo anno", "last year" | days_back 365 |
| "ultimi 2 anni", "last 2 years" | days_back 730 (the tool decides whether it can run) |
| "ad agosto", "in August" | 2025-08-01 to 2025-08-31 (the most recent August that is not in the future) |
| "a gennaio", "in January" | 2026-01-01 to 2026-01-15 (the month is in progress: it ends today) |
| "da agosto a settembre 2025" | 2025-08-01 to 2025-09-30 |
| "dal 1 ottobre", "since 1 October" | 2025-10-01 to 2026-01-15 |
| "il 3 novembre 2025", "on 3 November 2025" | 2025-11-03 to 2025-11-03 |
| "ieri", "yesterday" | 2026-01-14 to 2026-01-14 |
| "nel 2025", "in 2025" | 2025-01-01 to 2025-12-31 |
| "estate 2025", "summer 2025" | 2025-06-01 to 2025-08-31 |

- Seasons: no rule in the code decides their months. Use meteorological seasons unless the
  user says otherwise (spring March-May, summer June-August, autumn September-November,
  winter December-February), and name the months in the reply.
- A calendar period is never passed as days_back: "August to September" as days_back 60 would
  analyse the 60 days before today, a different period.
- A period that starts in the future cannot run: the tool answers with needs_user. An end date
  in the future with a past start date is rejected as fixable: retry with today as end_date,
  as the error says. Do not adjust dates before the tool has answered.

## Places

The geocoder chooses among the candidates; the model passes the place as the user named it.

- Descriptors that ask for a region (a town or village does not qualify): vallata, valle,
  regione, territorio, comprensorio, piana, pianura; valley, region.
- Descriptors that ask for a province: provincia, province.
- Words that state no kind of place: zona, area, dintorni, intorno a, attorno a, vicino a;
  area, zone, around, near, close to, surroundings, outskirts, vicinity.
- "Val" is part of many names ("Val d'Orcia") and an article alone is not a descriptor
  ("La Spezia").
- Qualifiers after commas narrow the search: "Casentino, Arezzo, Italia" is the valley in the
  province of Arezzo; "Casentino" alone matches a village near L'Aquila and the valley about
  equally, so the tool asks the user to choose.
- When the tool lists candidates, each one has the text to pass back (`location`), its kind
  and where it is. Pass that text exactly when the user picks one.
