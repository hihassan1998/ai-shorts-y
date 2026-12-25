# ai-shorts-y

Local vertical YouTube Shorts generation pipeline using `faceless-content-cli` and Ollama.

## Structure

- `.agents/skills/shorts-video-pipeline/SKILL.md` — Skill instructions for generating vertical Shorts with `faceless-content-cli` and Ollama (`qwen3:8b`).
- `.agents/skills/shorts-web-ui/SKILL.md` — Skill instructions for the Shorts web UI.
- `.gitignore` — Excludes generated outputs (`faceless-output/`, `output/`, media files) and local Python environments (`.venv/`, `__pycache__/`).

## Usage

From the `ai-shorts` workspace:

```bash
source .venv/bin/activate
faceless video "<topic>"
```

Generated videos are saved to `faceless-output/<slug>/video.mp4` (excluded from git).
