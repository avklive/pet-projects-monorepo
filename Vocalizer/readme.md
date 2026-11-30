# TTS Audio Trainer — Language Acquisition Through Child-Style Immersion

A local pipeline for generating and assembling language-learning audio tracks from bilingual texts (German original + two types of Russian translation) featuring customizable repetition templates, sentence-level caching, and built-in safeguards against API throttling and Bluetooth headphone auto-mute.

---

## 1. Methodology & Pedagogical Concept ("Learn as a Kid")

Traditional audio courses typically provide either a dry word-for-word gloss or continuous foreign speech without structural scaffolding. This tool uses a **three-layer model** for every sentence:

1. **`de` — German Original:** Native pronunciation, natural prosody, and speech rhythm.
2. **`ru_nat` — Natural (Literary) Translation:** Conveys the overall meaning and idiomatic context so the brain immediately grasps the situation as a whole.
3. **`ru_lit` — Literal (Interlinear) Translation:** Mirrors the German word order, verb-bracket structures (*Satzklammer*), case government, and fixed expressions word for word.

### How Repetition Templates Work (`tts_config.json`)

The assembler alternates audio layers and pauses to mimic how children naturally acquire a language—moving from general comprehension to structural awareness and active shadowing:

* **`learn as a kid`** *(designed for literature and complex prose, e.g., Thomas Mann's "Confessions of Felix Krull")*:
  `ru_nat` → *(0.4s)* → `de` → *(5s)* → `ru_lit` → *(0.5s)* → `de` → *(10s)* → `ru_lit` → *(0.5s)* → `de` → *(2s)* → `ru_lit` → *(2s)* → `de` → *(10s)*.
  Establishes meaning first, then pairs the literal breakdown with the German original followed by 10-second windows for active shadowing aloud, concluding with rhythmic reinforcement.
* **`Fuhrerschein`** *(designed for German driving license exam rules and road traffic regulations / StVO)*:
  `de` → *(2s)* → `ru_nat` → *(2s)* → `de` → *(2s)* → `ru_lit` → *(2s)* → `ru_nat` → *(2s)*.
  Starts directly with the German original to train real-world listening comprehension, followed by the natural meaning and exact legal phrasing.
* **`classic`** *(compact review mode)*:
  `de` → `ru_lit` → `de` → `ru_nat` → `de` with short `0.4–1.0s` pauses.

---

## 2. Prerequisites

1. **Python 3.10+** (uses PEP 604 union type annotations such as `str | None`).
2. **`edge-tts`** for cloud neural synthesis via Microsoft Edge voices (`de-DE-KatjaNeural`, `ru-RU-SvetlanaNeural`):
   ```bash
   pip install edge-tts
   ```
3. **`ffmpeg`** — required for slicing batched Edge TTS responses, converting WAV to MP3 during offline synthesis, and gapless concatenation of final tracks. Install via either method:
   * System-wide (recommended):
     ```bash
     winget install Gyan.FFmpeg
     ```
   * Or as a Python package (detected automatically by the scripts):
     ```bash
     pip install imageio-ffmpeg
     ```
4. **Local Offline Piper TTS** (`piper.exe` + ONNX models `de_DE-thorsten-high` and `ru_RU-irina-medium`):
   * **No manual setup required.** On the first `local` run or `dynamic` fallback, the script automatically downloads the Piper Windows binary and required voice models from Hugging Face into `./piper/` next to the scripts.

---

## 3. Directory & File Structure

Source code and generated media are kept separate: scripts live in your Git repository, while audio projects are stored under `raw_root` (defaults to `~/Downloads/TTS_Projects`).

```text
<Repository (tracked Folder Git) in>/
├── synthesize.py           # Hybrid audio clip generator (Edge TTS + Local Piper)
├── assemble.py             # Final MP3 track assembler using config templates
├── tts_config.json         # Paths, repetition templates, and project registry
├── README.md               # Documentation
└── piper/                  # (gitignored) auto-downloaded piper.exe and .onnx models

<raw_root>/TTS_Projects/
└── <project_name>/         # e.g., fuhrer or impostor
    ├── text/               # multi_file mode: source texts split into parts/chapters
    │   ├── 1 Grundregeln.txt
    │   ├── 2 Strassenbenutzung.txt
    │   ├── 11 Halten und Parken.txt
    │   └── 11.1 Sonderregeln.txt
    ├── raw/                # Sentence-level cache: de_<md5>.mp3, ru_lit_<md5>.mp3, ru_nat_<md5>.mp3
    ├── manifest.json       # Ordered clip map generated for assemble.py
    └── *.mp3               # Final assembled audio tracks
```

*(If a project folder does not contain a `text/` subdirectory, `synthesize.py` runs in `single_file` mode: it reads `text.txt` from the script directory, saves a copy to `<project_name>/source.txt`, and outputs a single MP3 track.)*

---

## 4. Source Text Format & Naming Conventions

### `.txt` File Structure (Strict Triplets)

Every entry in a source text file must consist of **exactly 3 non-empty lines** in the following order (`de`, `ru_lit`, `ru_nat`):

```text
§ 1 Grundregeln
Параграф 1 Основные правила
Параграф 1. Общие положения

(1) Die Teilnahme am Straßenverkehr erfordert ständige Vorsicht und gegenseitige Rücksicht.
(1) Участие в дорожном движении требует постоянной осторожности и взаимной внимательности.
(1) Участие в дорожном движении требует постоянной осмотрительности и взаимного уважения.
```

* Blank lines between triplets are ignored and encouraged for readability.
* If the total number of non-empty lines in a file is not divisible by 3, the script aborts with a clear error message pointing to the offending file so layers never go out of sync.

### File Naming & Natural Version Sorting

* **Multi-file mode (`<project>/text/*.txt`):**
  * Files are sorted by their leading numeric prefix with **decimal sub-version support**:
    `2 ...` → `10 ...` → `11 ...` → `11.1 ...` → `11.2 ...` → `11.10 ...`.
  * This lets you insert new sections (such as `11.1 Sonderregeln.txt`) into the middle of a course at any time without renumbering existing files.
  * Output MP3 files are named `<txt_stem>_<project_name>.mp3` (e.g., `11.1 Sonderregeln_fuhrer.mp3`).
* **Single-file mode (`text.txt`):**
  * Output MP3 files are named `<project_name>_<template_name>.mp3` (e.g., `impostor_learn as a kid.mp3`).
* **Character sanitization:** Characters forbidden in Windows filenames (`\ / : * ? " < > |`) are automatically replaced with `_`.

---

## 5. Incremental Generation, Caching & Hybrid Engine

### Content-Addressed Cache (`raw/`)

Every synthesized clip is stored in `raw/` as `<layer>_<12_char_md5>.mp3` (e.g., `de_11b07b2447b0.mp3`), where the MD5 hash is computed from `layer + normalized_text`:

* **Incremental updates:** Adding new `.txt` parts or editing a single sentence only synthesizes the new or modified lines; unchanged clips are reused immediately from cache.
* **Cross-engine compatibility:** Clips generated via `edge` and `local` share identical filenames—you can start generating in the cloud and finish offline without regenerating prior clips.
* **Orphan cleanup (`--prune`):** Old clips left behind after text edits remain in `raw/` until you pass `--prune`, which removes any `.mp3` files no longer referenced in the project.

### Three Generator Modes (`-g` / `--generator`)

1. **`dynamic` (default):** Sends uncached sentences to Edge TTS in mini-batches. If Microsoft throttles or drops the connection, it places Edge on a cooldown timer (`DYNAMIC_EDGE_COOLDOWN_SEC = 400s`), keeps synthesizing remaining sentences locally via Piper with zero idle time, and automatically resumes Edge TTS once the cooldown expires.
2. **`edge`:** Cloud Edge TTS only. On a batch error, waits out `DYNAMIC_EDGE_COOLDOWN_SEC` with a live countdown in the terminal and retries the same batch (up to `EDGE_MAX_COOLDOWNS_PER_BATCH` cycles).
3. **`local`:** Fully offline synthesis via local Piper TTS without making any network requests.

### Edge TTS Batching & Anti-Throttling

To avoid triggering Microsoft WebSocket rate limits from rapid per-sentence handshakes:
* Uncached sentences are joined with `\n\n` into mini-batches (default `10` sentences per request, configurable via `-b`).
* The returned MP3 batch is decoded to PCM and sliced back into individual sentence clips using **`SentenceBoundary`** timestamps from Edge TTS (with a fallback detector looking for inter-paragraph silences `>= 0.52s`). If boundaries inside a batch are ambiguous, the batch recursively bisects itself down to smaller chunks or single sentences.
* Human-like pacing is enforced between batches (`3.5–6.0s` base delay + `20%` of the downloaded audio duration up to `+5s`, plus an `18–28s` rest every 12 batches).

---

## 6. Audio & Text Processing Nuances

* **Legal & List Marker Normalization (`prepare_tts_text`):**
  * Leading `§ 12` markers are expanded before synthesis to `Paragraf 12.` (`de`) and `Параграф 12.` (`ru`) so TTS engines pronounce the section sign reliably.
  * Leading parenthesized item numbers like `(3a)` are normalized to `3a. ` for a natural prosodic pause.
* **Bluetooth & Player Wake-Up Protection (`assemble.py`):**
  * A `0.35s` lead-in buffer (`INITIAL_LEAD_IN_SEC`) is prepended to every final MP3 so media players and Bluetooth headphones wake up before the first syllable is spoken.
  * Template pauses (`pause:10`, etc.) are filled with imperceptible comfort noise (`COMFORT_NOISE_AMP = 12`, ~`-68 dBFS`) rather than digital zeros, preventing Windows audio drivers and wireless headsets from entering power-saving `auto-mute` during long shadowing pauses.
* **Clean Clip Splicing:** When decoding cached MP3s from `raw/`, empty codec padding is trimmed while preserving a `40ms` margin before speech onset and after speech decay, then encoded into a single `24 kHz`, `64 kbps` mono MP3.

---

## 7. Configuration (`tts_config.json`) & CLI Usage

### Example `tts_config.json`

```json
{
  "raw_root": "C:\\Users\\admin\\Downloads\\TTS_Projects",
  "default_template": "learn as a kid",
  "templates": {
    "learn as a kid": [
      "ru_nat", "pause:0.4", "de", "pause:5",
      "ru_lit", "pause:0.5", "de", "pause:10",
      "ru_lit", "pause:0.5", "de", "pause:2",
      "ru_lit", "pause:2", "de", "pause:10"
    ],
    "Fuhrerschein": [
      "de", "pause:2", "ru_nat", "pause:2",
      "de", "pause:2", "ru_lit", "pause:2",
      "ru_nat", "pause:2"
    ]
  },
  "projects": {
    "fuhrer": {
      "path": "C:\\Users\\admin\\Downloads\\TTS_Projects\\fuhrer",
      "template": "Fuhrerschein"
    }
  }
}
```

Valid tokens inside any template list: `de`, `ru_lit`, `ru_nat`, and `pause:<seconds>` (supports decimals such as `pause:0.4`).

### Common CLI Commands

```bash
# 1. Interactive mode (prompts for project name, generator mode, and assembly)
python synthesize.py

# 2. Generate project 'fuhrer' in hybrid mode, prune unused cache, and auto-assemble
python synthesize.py -p fuhrer -g dynamic --prune --assemble

# 3. Edge-only mode with a smaller batch size (e.g., 5 sentences per request)
python synthesize.py -p fuhrer -g edge -b 5 --assemble

# 4. Fully offline generation using local Piper TTS
python synthesize.py -p impostor -g local --assemble

# 5. Re-assemble existing cached clips using a different template without re-synthesizing
python assemble.py -p fuhrer -t "learn as a kid"

# 6. Batch-assemble all projects registered in tts_config.json
python assemble.py --all
```