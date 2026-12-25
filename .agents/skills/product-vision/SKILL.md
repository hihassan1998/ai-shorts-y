---
name: product-vision
description: Product vision and creator workflow for ai-shorts-y. Defines the personal YouTube Shorts studio goals, editable script/context workflow, and iterative regeneration requirements.
---

# Product Vision: Personal Local YouTube Shorts Studio

## Purpose
Build a personal, local-first Web UI for creating high-quality vertical YouTube Shorts for a new YouTube channel, with full creative control over scripts, context, and visuals.

## Core Creator Workflow
1. **Prompt & Context Input**: Enter a video topic and optional channel/style context (tone, audience, visual style).
2. **Dynamic Video Generation**:
   - Generate a multi-scene script (narration + detailed visual prompts) with Ollama (`qwen3:8b`).
   - Generate vertical FLUX images (`sd-cli`) sequentially.
   - Generate spoken voiceover + timed subtitles (`edge-tts`).
   - Assemble a dynamic 9:16 MP4 with camera motion (`zoompan`), scene transitions (`xfade`), and burned-in captions (`ffmpeg`).
3. **Inspect & Edit Script / Context Files in the UI**:
   - View and edit each scene's **narration** and **image prompt**, as well as the project's **script/context files** (`scenes.json`, `script.txt`, `context.txt`) directly in the Web UI after creation.
4. **Iterative Regeneration**:
   - Save edits to the script or context files and trigger **re-generation** from the edited state:
     - Rebuild voiceover + video only (fast, when only narration/captions changed).
     - Regenerate scene images + voiceover + video (when image prompts or context changed).
     - Regenerate script from updated context.
