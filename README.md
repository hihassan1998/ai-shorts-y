# ai-shorts-y

Local vertical (9:16) YouTube Shorts Studio powered by **Ollama**, **stable-diffusion.cpp (`sd-cli` + FLUX.1-schnell)**, **Edge TTS**, and **FFmpeg**, featuring an interactive **FastAPI Web UI** with editable scripts/context, per-scene regeneration, and a **Stop Generation** control.

---

## Architecture

### Shorts Studio Pipeline (`backend/main.py` + `frontend/index.html`)

```text
Topic + Optional Context + Scene Count (5 / 8 / 10) + Image Mode (Fast / HD)
  │
  ▼
1. Ollama (qwen3:8b)         ──► N-scene JSON script + YouTube upload pack
  │                              (titles, description, tags, Gemini thumbnail prompt)
  │                              unloads model immediately (keep_alive: 0)
  ▼
2. sd-cli (FLUX.1-schnell)   ──► Vertical PNGs (448×768 Fast or 512×896 HD, 4 steps)
  │                              generated sequentially to protect unified memory
  ▼
3. edge-tts (per-scene)      ──► scene_1..N.mp3 + WordBoundary timings
  │                              concatenated into voiceover.mp3 + 2–4 word captions.ass
  ▼
4. ffmpeg                    ──► 1080×1920 H.264/AAC MP4 synced to each scene's audio
                                 with Ken Burns motion (zoompan), xfade transitions,
                                 color polish, and burned-in Shorts captions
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
- **FFmpeg & FFprobe**: installed on `PATH` with `libx264`, `aac`, `ass`/`subtitles`, `zoompan`, and `xfade`

> **Unified Memory Constraint:** Do not run Ollama inference and `sd-cli` image generation concurrently. The backend sets `keep_alive: 0` on Ollama requests and generates scene images sequentially.

---

## Project Structure

```text
ai-shorts-y/
├── backend/
│   └── main.py                             # FastAPI studio server, cancellable pipeline, edit/regen APIs
├── frontend/
│   └── index.html                          # Shorts Studio UI (editor, stop button, player)
├── .agents/
│   └── skills/
│       ├── product-vision/SKILL.md         # Creator studio vision & iterative editing requirements
│       ├── project-workflow/SKILL.md       # Implementation plan & manual verification workflow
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

Open [http://127.0.0.1:3000](http://127.0.0.1:3000) in your browser.

---

## API Reference

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/` | Serves `frontend/index.html`. |
| `POST` | `/generate` | Accepts `{"topic", "context", "scene_count", "image_size"}`, runs the full pipeline, and returns project + `video_path` + `youtube` pack. |
| `POST` | `/stop` | Cancels the active generation and terminates any running subprocess (`sd-cli` / `ffmpeg`). |
| `GET` | `/status` | Returns live job progress (`state`, `step`, `progress`, `topic`, `slug`, `video_path`, `images`). |
| `GET` | `/outputs` | Lists all projects found in `outputs/`. |
| `GET` | `/outputs/{slug}/project` | Returns `topic`, `context`, `scenes`, `script`, `images`, and `video_path`. |
| `PUT` | `/outputs/{slug}/project` | Saves edited `context` and `scenes` to `context.txt`, `scenes.json`, and `script.txt`. |
| `POST` | `/outputs/{slug}/regenerate` | Regenerates from saved edits (`mode`: `"video_only"`, `"images_and_video"`, or `"full"`). |
| `POST` | `/outputs/{slug}/scenes/{idx}/regenerate` | Regenerates a single scene's image and rebuilds the video. |

---

## Generated Outputs & Git Policy

- Web UI projects are saved under `outputs/<slug>/` (`topic.txt`, `context.txt`, `scenes.json`, `script.txt`, `scene_*.png`, `scene_*.mp3`, `captions.ass`, `voiceover.mp3`, `video.mp4`).
- CLI outputs are saved under `faceless-output/<slug>/`.
- Both `outputs/` and `faceless-output/` (along with `*.mp4`, `*.png`, `*.jpg`, `*.wav`, `*.mp3`, and `.venv/`) are ignored by `.gitignore` and must not be committed.
