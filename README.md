# ai-shorts-y

Local vertical YouTube Shorts generation pipeline and Web UI using Ollama (`qwen3:8b`), `sd-cli` (FLUX.1-schnell), `edge-tts`, and `ffmpeg`.

## Structure

- `backend/main.py` — FastAPI backend serving the Web UI and running the sequential pipeline (`POST /generate`, `GET /status`, `GET /outputs`).
- `frontend/index.html` — Static Web UI with topic input, live progress polling, script & scene image preview, and 9:16 video player.
- `.agents/skills/shorts-video-pipeline/SKILL.md` — CLI skill instructions (`faceless-content-cli`).
- `.agents/skills/shorts-web-ui/SKILL.md` — Web UI skill instructions.
- `.gitignore` — Excludes `outputs/`, `faceless-output/`, `output/`, media files, and `.venv/`.

## Running the Web UI

From the `ai-shorts-y` directory (using the parent workspace `.venv`):

```bash
../.venv/bin/uvicorn backend.main:app --host 127.0.0.1 --port 3000
```

Then open [http://localhost:3000](http://localhost:3000). Generated files are saved to `outputs/<slug>/` (excluded from git).
