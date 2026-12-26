# Voice architecture

[README](../README.md) · [Architecture](architecture.md) · [EO science](eo-science.md) · [Skills](skills-and-progressive-disclosure.md) · **Voice** · [MCP and Google Cloud](mcp-and-enterprise-gcp.md) · [MCP demo](mcp-demo.md) · [Evals and limitations](evals-and-limitations.md) · [Development](development.md)

Hold Space, say what you want to see, and the map moves while the agent is still answering. This page follows a
spoken request through the browser, the API and the models, then documents the controls and the endpoints.

Speech goes through this API to Gemini models. The browser's own speech recogniser is not used.

## A spoken request, end to end

```mermaid
sequenceDiagram
    actor U as You
    participant W as Web app
    participant A as API
    participant G as Gemini
    U->>W: hold Space and talk
    W->>A: POST /api/transcribe (webm, ogg or mp4)
    A->>G: audio + glossary of EO terms
    G-->>A: text, or [silence]
    A-->>W: transcript, acronyms spelt one way
    W->>A: POST /api/chat/stream, input_mode voice
    Note over A: NDVI or NDWI unclear?<br/>code asks, nothing is launched
    A-->>W: skill, tool, ui events
    Note over W: on "ui" the map flies to the area
    A-->>W: done: text + spoken_text
    W->>A: POST /api/tts
    A-->>W: PCM, 24 kHz, in chunks
    W-->>U: voice (Space or Enter interrupts it)
```

| Stage | Where | What it guards against |
|---|---|---|
| Recording | `useSmartVoice.ts` | A slip of the finger (under 0.4 s), an open microphone (silence, no speech, 60 s), a silent clip sent to a model |
| Transcription | `api/stt.py` | Speech invented on silence, acronyms spelt in several ways, a transcript in another alphabet |
| The index question | `agent/index_choice.py` | The wrong analysis, launched with no error to notice |
| The chat stream | `api/chat_stream.py` | Waiting for the whole reply before the map moves |
| Speech | `api/tts.py` | A failure in the middle of a response already started, reading out IDs and SQL |
| Playback | `useVoiceOutput.ts` | Gaps between chunks, two voices at once, a reply that goes on while you talk |

## Which models

The model ids come only from the environment (`GEMINI_STT_MODEL`, `GEMINI_TTS_MODEL` and their fallbacks, see
[Configuration](development.md#configuration)). Nothing is hard-coded, and with no model set the voice is off and the
app says so.

**One family is excluded in code.** `stt_models()` drops every id that starts with `gemini-4`, whatever `.env` says:
those models invent speech on silence. The app drops a clip with no sound, but a noisy one still goes through, and an
invented sentence would run as a request. `scripts/check_models.py` tests a model on silence before you adopt it.

**The glossary is a spelling aid.** The prompt lists the app's terms (Sentinel-2, NDVI, MNDWI, LISA, PostGIS, SCL, place
names such as Fiesole and Casentino, "copertura nuvolosa", "ettari") "only to spell words that were really spoken".
Code then normalises what is left: "n d v i" and "N.D.V.I." become `NDVI`, "sentinel due" becomes `Sentinel-2`. "NDV" is
left as heard, because it could be either index.

## Barge-in and playback

- **Talking stops the voice.** Every start of a recording first stops the reply being read: the request to `/api/tts` is
  aborted, the scheduled audio is dropped, and a late chunk of the old reply is never played.
- **No gaps.** Each chunk is scheduled on the Web Audio clock at the end of the previous one, with a 40 ms head start for
  the first. A 16-bit sample cut between two chunks is put back together.
- **The first chunk decides.** The server waits for the first audio before it answers, so a model that fails gives a plain
  HTTP error, or the fallback model speaks. After the first chunk the model does not change.
- **A small LRU cache.** The last 64 complete replies are kept in the API's memory, by voice and text: short confirmations
  repeat. A truncated reply is not cached.
- **What is read.** `prepare_spoken_text` (`eo_brain/agent/spoken.py`) removes markdown, tables, URLs, UUIDs and SQL. It
  only removes and trims: it never changes a word or a number.

## The voice button

One round button (`VoiceOrb.tsx`) shows the state by colour, and by its size when there is sound:

| State | Look |
|---|---|
| Ready | Cyan microphone |
| Listening | Red; it grows with your voice |
| Transcribing, or the agent is working | Cyan, with a turning ring |
| Speaking | Green; it grows with the reply's sound |
| Not configured, or the API is down | Dimmed, with the reason next to it |

Above it appear the current step, the last sentence as a subtitle for a few seconds, and the NDVI / NDWI buttons when the
agent asks. The turning ring and the transitions respect the system's reduced-motion setting.

## The web app: voice and keyboard

| Key | What it does |
|---|---|
| Space, held | Talk while you hold; release to send. Under 0.4 s it counts as a slip and is dropped. |
| Enter, outside a text box | Start talking, and again to stop. It also stops by itself after 2.5 s of silence, or after 8 s without a word. With "Auto-send voice" off and a draft in the box, it sends the draft. |
| Esc | Cancel the recording or its transcription; otherwise silence the voice. |
| M / C / L | Mute the voice / open the chat / open layers and history. |

- The round button at the bottom does what Enter does, for touch and mouse. Any recording ends after 60 s.
- Starting to talk silences a reply that is being read.
- Space and Enter keep their usual meaning in a text box and on a focused button or link. No shortcut fires together with Ctrl, Alt or Meta.
- **A typed request is answered in text, a spoken one also aloud.** When the job of a spoken request ends, one sentence says that the map is ready, and the coverage if it is low. "Ascolta" under a reply reads that one.
- **"Auto-send voice"** (settings, on by default) sends the transcript as soon as it is ready. Off, the transcript goes into the text box, to read and correct first.
- Settings also hold the voice, the speech-to-text model and language, the state of each service and the list of skills. They are kept in the browser (`localStorage`).

### NDVI or NDWI: the app asks

Spelt out in Italian, "NDVI" and "NDWI" sound almost the same, and speech-to-text confuses them. A wrong index is a different analysis, with no error to notice. So a **dictated** request that names one of the two only by its acronym starts nothing. The agent asks "vegetation or water?", two words that do not sound alike, and the app shows a button for each.

- **The check is code, not a prompt** (`eo_brain/agent/index_choice.py`): the launch is refused until the user has said which one, and the model cannot skip it. The place and the period of the request are kept for the answer.
- Saying the word in the first place ("la vegetazione di Pisa", "NDWI, the water in Pisa") launches at once. Typed text and the other analyses are never asked about.
- The answer has to be the word. A dictated answer that is again an acronym is asked again, except a clear "NDWI".
- Why not a better prompt: on 2026-12-21, with synthetic Italian speech, `gemini-transcribe-1` wrote NDVI for 3 of 4 clips that spelt out NDWI, and never the reverse (4 clips of NDVI). Adding a hint about the two spellings to the prompt changed nothing.
- A one-word "Acqua." came back as "agua" or in Devanagari in the same tests. The transcription step corrects the first and passes the second to the next model.

## Voice and streaming endpoints

The API transcribes speech, speaks a reply and streams a chat turn, with Gemini models. The web app uses all four endpoints; any other client can.

| Endpoint | What it does |
|---|---|
| `POST /api/transcribe` | Multipart field `audio` (webm, ogg, wav or mp4, at most 10 MB), optional `?lang=auto\|it\|en` and `?model=` (one of the configured models). Returns `text`, `model` and `latency_ms`. |
| `POST /api/tts` | JSON `text` and optional `voice` (`Charon` or `Aoede`). Streams raw PCM: 16-bit little-endian, mono, 24 kHz. At most 600 characters once markdown, URLs, IDs and SQL are removed. |
| `POST /api/chat/stream` | The same request as `POST /api/chat`, answered as NDJSON, one event per line, while the agent works. |
| `GET /api/status` | What is up and what is configured: database, agent, data agent, MCP Toolbox, speech models, voices, skills. It makes no model call, and the Toolbox state can be 30 seconds old. |

**Transcription** (`eo_brain/api/stt.py`).

- The prompt carries a glossary of the app's terms, and code writes the acronyms in one form afterwards ("n d v i" becomes `NDVI`, "sentinel due" becomes `Sentinel-2`, a cut "NDW" becomes `NDWI`).
- The model is told to answer `[silence]` when nobody speaks, and that answer becomes an empty text. On 2026-12-21 `gemini-3.5-transcribe` and `gemini-transcribe-1` returned nothing on two seconds of silence and of noise. Other models may invent speech: `scripts/check_models.py` tests a model on silence.
- `gemini-4-*` models are never used here, whatever `.env` says, because they invent speech on silence.
- The text goes back to the client. The endpoint does not send it to the agent.

**Speech** (`eo_brain/api/tts.py`).

- The first audio chunk is awaited before the response starts, so a failure is a plain 502 and not a broken stream.
- Once audio has been sent the model does not change: an error after that point ends the stream early. Only complete replies are cached (the last 64, in memory).

Both try the configured model, then the fallback. A model that answers 429 is tried last for the next 10 minutes. Without a model or a key they answer 503.

**The chat stream** (`eo_brain/api/chat_stream.py`) sends these events:

| `type` | When | Fields |
|---|---|---|
| `skill` | A skill (`L2`) or one of its references (`L3`) was read | `name`, `level`, and `reference` for `L3` |
| `tool` | An action tool answered | `name`, `source`, `ok`, `ms` |
| `ui` | A job was launched or a stored analysis was loaded: the map can move now | `job_id`, `bbox`, `load_layer` (tile URLs of a stored analysis, `null` for a new job) |
| `done` | Last line | the `/api/chat` reply: `text`, `job_id`, `bbox`, `query`, `session_id`, plus `spoken_text`, `skills_loaded`, `tool_trace`, `model`, `clarify` |
| `error` | Last line, instead of `done` | `detail` |

A launched job starts when its row is written, not when the model has finished its reply, and it runs to the end if the client disconnects. `POST /api/chat` and the stream accept `response_mode: "voice"`: the reply is worded for listening, and `spoken_text` holds it without markup, ready for `/api/tts`. They also accept `input_mode: "voice"`, for a message that was dictated: only then does the agent ask [NDVI or NDWI](#ndvi-or-ndwi-the-app-asks), and `clarify` in the reply names the options (`{"kind": "index", "heard": "ndvi", "options": ["ndvi", "ndwi"]}`).

`GET /jobs` lists the latest jobs (`?limit=`, up to 100, and `?status=`) with place, period, bounding box and coverage.
