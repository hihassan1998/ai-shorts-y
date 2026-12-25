---
name: shorts-web-ui
description: Build and run a local web UI on localhost:3000 that turns a topic into a finished Short using Ollama, sd-cli FLUX, and faceless-content-cli. Use when the user wants a browser-based video generator.
---

# Shorts Web UI

## Architecture
- Backend: FastAPI on port 8000
- Frontend: static HTML on port 3000 (served by FastAPI or a simple http.server)
- Pipeline: topic → Ollama script → sd-cli images → faceless voiceover → ffmpeg final MP4

## Prerequisites (already verified on this machine)
- Ollama running with qwen3:8b
- sd-cli at ~/hassan-workspace/anotherAI/ai-shorts/bin/sd-cli
- FLUX models at ~/hassan-workspace/anotherAI/ai-shorts/models/
- faceless-content-cli installed in ~/hassan-workspace/anotherAI/ai-shorts/.venv
- ffmpeg with drawtext support

## Steps
1. Create backend/main.py with:
   - POST /generate: accepts {topic}, runs pipeline, returns {video_path, script, images}
   - GET /outputs: lists generated videos
   - Serve frontend at /
2. Create frontend/index.html with:
   - Text input for topic
   - "Generate" button
   - Progress display (polling /status or SSE)
   - Video player for the result
3. Run: `uvicorn backend.main:app --host 127.0.0.1 --port 3000`
4. Open http://localhost:3000

## Pipeline details
- Script: `ollama run qwen3:8b "Write a 5-scene script about: {topic}"`
- Images: call sd-cli with the exact command already verified: