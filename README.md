# ai-shorts-y

Local vertical (9:16) YouTube Shorts generator powered by **Ollama**, **stable-diffusion.cpp (`sd-cli` + FLUX.1-schnell)**, **Edge TTS**, and **FFmpeg**, with both a **FastAPI Web UI** and a **CLI pipeline**.

---

## Architecture

### Web UI Pipeline (`backend/main.py` + `frontend/index.html`)

```text
Topic
  │
  ▼
1. Ollama (qwen3:8b)         ──► 5-scene JSON script (narration + image_prompt)
  │                              unloads model immediately (keep_alive: 0)
  ▼
2. sd-cli (FLUX.1-schnell)   ──► 5 vertical 512×896 PNGs (4 steps, Euler)
  │                              generated sequentially to protect unified memory
  ▼
3. edge-tts                  ──► voiceover.mp3 (en-US-AriaNeural)
  │
  ▼
4. ffmpeg                    ──► 1080×1920 H.264/AAC MP4 with title overlay (drawtext)
```

### CLI Pipeline (`faceless-content-cli`)

Defined in `.agents/skills/shorts-video-pipeline/SKILL.md`, using `faceless video "<topic>"` to produce `faceless-output/<slug>/video.mp4`.

---

## Prerequisites

The pipeline expects the following tools and models in the parent `ai-shorts` workspace (`../`):

- **Python virtualenv**: `../.venv` with `fastapi`, `uvicorn`, `edge-tts`, and `faceless-content-cli`
- **Ollama**: running locally on `http://127.0.0.1:11434` with `qwen3:8b` pulled
- **stable-diffusion.cpp**: `../bin/sd-cli`
- **FLUX models** in `../models/`:
  - `flux1-schnell-Q4_0.gguf`
  - `clip_l.safetensors`
  - `t5xxl_fp16.safetensors`
  - `ae.safetensors`
- **FFmpeg & FFprobe**: installed on `PATH` with `libx264`, `aac`, and `drawtext` filter support

> **Unified Memory Constraint:** Do not run Ollama inference and `sd-cli` image generation concurrently. The backend sets `keep_alive: 0` on Ollama requests and generates scene images one at a time.

---

## Project Structure

```text
ai-shorts-y/
├── backend/
│   └── main.py                             # FastAPI server, pipeline runner, static mounts
├── frontend/
│   └── index.html                          # Single-page Web UI (topic form, progress bar, player)
├── .agents/
│   └── skills/
│       ├── shorts-video-pipeline/SKILL.md  # CLI pipeline skill
│       └── shorts-web-ui/SKILL.md          # Web UI skill
├── .gitignore                              # Excludes outputs/, faceless-output/, output/, media, .venv/
└── README.md
```

---

## Running the Web UI

Start the FastAPI server from inside `ai-shorts-y/`:

```bash
cd ai-shorts-y
../.venv/bin/uvicorn backend.main:app --host 127.0.0.1 --port 3000
```

Open [http://127.0.0.1:3000](http://127.0.0.1:3000) in your browser, enter a topic (e.g. `why the sky is blue`), and click **Generate**.

---

## API Reference

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/` | Serves `frontend/index.html`. |
| `POST` | `/generate` | Accepts `{"topic": "<topic>"}`, runs the full pipeline, and returns `{"video_path", "script", "images"}`. Returns `409` if a job is already running. |
| `GET` | `/status` | Returns live job progress: `{"state", "step", "progress", "topic", "video_path", "script", "images", "error"}`. |
| `GET` | `/outputs` | Lists all generated Shorts found in `outputs/<slug>/video.mp4`. |
| `GET` | `/outputs/<slug>/<file>` | Serves generated `video.mp4`, `voiceover.mp3`, `script.txt`, and `scene_1.png`–`scene_5.png`. |

### Example `curl` Request

```bash
curl -X POST http://127.0.0.1:3000/generate \
  -H "Content-Type: application/json" \
  -d '{"topic": "why the sky is blue"}'
```

---

## CLI Usage (`faceless-content-cli`)

From the parent `ai-shorts/` directory:

```bash
source .venv/bin/activate
faceless video "why the sky is blue"
```

CLI outputs are written to `../faceless-output/<slug>/video.mp4`.

---

## Generated Outputs & Git Policy

- Web UI outputs are saved under `outputs/<slug>/` (`script.txt`, `scene_1.png`–`scene_5.png`, `voiceover.mp3`, `video.mp4`).
- CLI outputs are saved under `faceless-output/<slug>/`.
- Both `outputs/` and `faceless-output/` (along with `*.mp4`, `*.png`, `*.jpg`, `*.wav`, `*.mp3`, and `.venv/`) are ignored by `.gitignore` and must not be committed.
