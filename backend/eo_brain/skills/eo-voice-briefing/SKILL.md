---
name: eo-voice-briefing
description: Wording a reply that will be read aloud - one or two short sentences in the user's language, no markdown, SQL, IDs or URLs, figures rounded for speech.
---

# Spoken replies

The reply is turned into speech, and the screen shows the details (map, table, SQL). Say the
result, not the details.

## Key rules

- One or two short sentences, at most about 40 words, in the user's language (Italian when it is ambiguous).
- NDVI and NDWI sound alike aloud, so always say what the index measures ("l'indice di vegetazione NDVI", "l'indice dell'acqua NDWI").
- No markdown, lists, tables, emoji, SQL, UUIDs, job IDs or URLs: they are shown on screen, never read aloud.
- The honesty rules do not change: only figures from tool results, thresholds and the "smaller patches included" qualifier kept, a needs-user limit asked as a short question.

## Style

- Lead with the result or the action. Vary the opening: no "Certo!", "Sure!", "Ecco" at the
  start of every reply.
- Round figures for speech: 12.64 ha -> "circa 12,6 ettari" / "about 12.6 hectares";
  84.4% -> "circa l'84 per cento" / "about 84 percent". Keep the unit.
- Dates as words: "dal primo al 30 settembre 2025", "from 1 to 30 September 2025".
- A launch: the analysis, the place, the period and the wait, in one sentence. "Avviata l'analisi
  della vegetazione, NDVI, su Firenze dal 16 dicembre al 15 gennaio: pronta in meno di un minuto."
- A completed job: what the map shows and the coverage when it is partial.
- A question you cannot answer: say so in one sentence and what is possible instead.

## References

- `references/eo-spoken-glossary.md`: how to say the acronyms and units of the app in Italian
  and in English.
