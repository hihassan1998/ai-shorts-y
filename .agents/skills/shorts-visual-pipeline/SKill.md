---
name: shorts-visual-pipeline
description: Generate a vertical Short with AI scene images, Ken Burns motion, voiceover, and FFmpeg assembly. Use when the user wants a video with actual visuals, not just text on a solid background.
---

# Shorts Visual Pipeline (FLUX + Ken Burns + FFmpeg)

## Pipeline
Topic → Ollama script → split into N scenes → sd-cli FLUX generates N images →
FFmpeg zoompan turns each image into a 4s clip → concat clips → overlay voiceover → final MP4

## Prerequisites (verified on this machine)
- sd-cli at ~/hassan-workspace/anotherAI/ai-shorts/bin/sd-cli
- FLUX models at ~/hassan-workspace/anotherAI/ai-shorts/models/
- ffmpeg with zoompan filter (standard in Debian ffmpeg)
- Ollama with qwen3:8b

## Steps
1. Write topic to a temp file, call Ollama to generate a script with N scene descriptions
2. For each scene, run sd-cli:sd-cli --diffusion-model models/flux1-schnell-Q4_0.gguf
--vae models/ae.safetensors --clip_l models/clip_l.safetensors
--t5xxl models/t5xxl_fp16.safetensors
-p "<scene prompt>" -W 512 -H 512 --steps 4 -o outputs/scene_N.png
text

3. For each image, use ffmpeg zoompan to create a 4-second clip:

ffmpeg -loop 1 -i outputs/scene_N.png -vf
"scale=8000:-1,zoompan=z='zoom+0.005':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=100:s=1080x1920:fps=25,trim=duration=4,format=yuv420p"
-c:v libx264 -preset fast -crf 23 -pix_fmt yuv420p outputs/clip_N.mp4
text

4. Concatenate all clips with ffmpeg concat demuxer
5. Generate voiceover with faceless or edge-tts
6. Mux voiceover + video: `ffmpeg -i video.mp4 -i voice.mp3 -c:v copy -c:a aac -shortest final.mp4`

## Constraints
- Run sd-cli sequentially (unified memory)
- Never commit outputs/ to git
- Use 512x512 for initial validation (Radeon 840M Vulkan known issue above 768²)