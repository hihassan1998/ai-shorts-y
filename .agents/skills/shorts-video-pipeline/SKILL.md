---
name: shorts-video-pipeline
description: Generate a vertical YouTube Short from a topic using the local faceless-content-cli pipeline with Ollama. Use when the user asks to create a Short, generate a video, or produce vertical content.
---

# Shorts Video Pipeline (faceless-content-cli + Ollama)

## Prerequisites
- Working directory: ~/hassan-workspace/anotherAI/ai-shorts
- Virtualenv: .venv (activate before running faceless)
- Ollama running with qwen3:8b available
- faceless-content-cli installed and patched (drawtext filter enabled)

## Steps
1. `cd ~/hassan-workspace/anotherAI/ai-shorts`
2. `source .venv/bin/activate`
3. Run: `faceless video "<topic>"`
4. Output is saved to `faceless-output/<slug>/video.mp4`
5. Report the full path to the user

## Constraints
- Never commit `faceless-output/` to git
- Do not run Ollama chat and sd-cli image generation simultaneously (unified memory)