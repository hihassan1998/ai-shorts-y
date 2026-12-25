import asyncio
import json
import re
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

REPO_DIR = Path(__file__).resolve().parent.parent
WORKSPACE_DIR = REPO_DIR.parent
OUTPUTS_DIR = REPO_DIR / "outputs"
FRONTEND_DIR = REPO_DIR / "frontend"

SD_CLI = WORKSPACE_DIR / "bin" / "sd-cli"
MODELS_DIR = WORKSPACE_DIR / "models"
EDGE_TTS = WORKSPACE_DIR / ".venv" / "bin" / "edge-tts"

OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Shorts Web UI")
app.mount("/outputs", StaticFiles(directory=str(OUTPUTS_DIR)), name="outputs")

status_state: dict[str, Any] = {
    "state": "idle",
    "step": "Idle",
    "progress": 0,
    "topic": "",
    "video_path": None,
    "script": None,
    "images": [],
    "error": None,
}


class GenerateRequest(BaseModel):
    topic: str


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "short"


def _set_status(
    state: str,
    step: str,
    progress: int,
    topic: str = "",
    video_path: str | None = None,
    script: str | None = None,
    images: list[str] | None = None,
    error: str | None = None,
) -> None:
    status_state.update(
        {
            "state": state,
            "step": step,
            "progress": progress,
            "topic": topic,
            "video_path": video_path,
            "script": script,
            "images": images if images is not None else [],
            "error": error,
        }
    )


def _generate_script_with_ollama(topic: str) -> list[dict[str, str]]:
    prompt = (
        f"Write a 5-scene YouTube Short script about: {topic}\n"
        "Return ONLY valid JSON with a \"scenes\" array of exactly 5 objects. "
        "Each object must have:\n"
        "- \"narration\": 1-2 short, engaging spoken sentences.\n"
        "- \"image_prompt\": a vivid vertical cinematic visual description with no text or words in the image."
    )
    payload = json.dumps(
        {
            "model": "qwen3:8b",
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "think": False,
            "keep_alive": 0,
            "options": {"num_predict": 1024},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:11434/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    raw = data.get("response", "").strip()
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()

    match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if match:
        try:
            parsed = json.loads(match.group(0))
            scenes = parsed.get("scenes", [])
            if isinstance(scenes, list) and len(scenes) >= 1:
                normalized = []
                for s in scenes[:5]:
                    narr = str(s.get("narration", "")).strip()
                    img_p = str(s.get("image_prompt", "")).strip()
                    if narr:
                        normalized.append(
                            {
                                "narration": narr,
                                "image_prompt": img_p or f"Cinematic vertical scene about {topic}",
                            }
                        )
                if normalized:
                    return normalized
        except json.JSONDecodeError:
            pass

    lines = [ln.strip("-*0123456789. ") for ln in raw.splitlines() if ln.strip()]
    scenes = []
    for ln in lines[:5]:
        scenes.append(
            {
                "narration": ln,
                "image_prompt": f"Cinematic vertical scene illustrating: {ln}",
            }
        )
    if not scenes:
        scenes = [
            {
                "narration": f"Here is the fascinating science behind {topic}.",
                "image_prompt": f"Cinematic vertical visualization of {topic}",
            }
        ]
    return scenes


def _generate_image(prompt: str, out_path: Path) -> None:
    cmd = [
        str(SD_CLI),
        "--diffusion-model",
        str(MODELS_DIR / "flux1-schnell-Q4_0.gguf"),
        "--clip_l",
        str(MODELS_DIR / "clip_l.safetensors"),
        "--t5xxl",
        str(MODELS_DIR / "t5xxl_fp16.safetensors"),
        "--vae",
        str(MODELS_DIR / "ae.safetensors"),
        "-p",
        prompt,
        "-W",
        "512",
        "-H",
        "896",
        "--steps",
        "4",
        "--cfg-scale",
        "1.0",
        "--sampling-method",
        "euler",
        "-o",
        str(out_path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _generate_voiceover(script_text: str, audio_path: Path) -> None:
    cmd = [
        str(EDGE_TTS),
        "--voice",
        "en-US-AriaNeural",
        "--text",
        script_text,
        "--write-media",
        str(audio_path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _get_audio_duration(audio_path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(audio_path),
    ]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return max(float(res.stdout.strip()), 3.0)


def _assemble_video(
    image_paths: list[Path],
    audio_path: Path,
    output_video: Path,
    topic: str,
) -> None:
    duration = _get_audio_duration(audio_path)
    per_image = duration / len(image_paths)

    inputs: list[str] = []
    filter_parts: list[str] = []
    for idx, img in enumerate(image_paths):
        inputs.extend(["-loop", "1", "-t", f"{per_image:.3f}", "-i", str(img)])
        filter_parts.append(
            f"[{idx}:v]scale=1080:1920:force_original_aspect_ratio=increase,"
            f"crop=1080:1920,setsar=1,fps=30[v{idx}]"
        )

    concat_inputs = "".join(f"[v{i}]" for i in range(len(image_paths)))
    safe_title = topic.replace("'", r"\'").replace(":", r"\:")
    filter_complex = (
        ";".join(filter_parts)
        + f";{concat_inputs}concat=n={len(image_paths)}:v=1:a=0,"
        + f"drawtext=text='{safe_title}':fontcolor=white:fontsize=54:"
        + "box=1:boxcolor=black@0.55:boxborderw=18:x=(w-text_w)/2:y=120[vout]"
    )

    cmd = [
        "ffmpeg",
        "-y",
        *inputs,
        "-i",
        str(audio_path),
        "-filter_complex",
        filter_complex,
        "-map",
        "[vout]",
        "-map",
        f"{len(image_paths)}:a",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(output_video),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _run_pipeline(topic: str) -> dict[str, Any]:
    slug = _slugify(topic)
    out_dir = OUTPUTS_DIR / slug
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        _set_status("running", "Generating 5-scene script with Ollama (qwen3:8b)...", 10, topic=topic)
        scenes = _generate_script_with_ollama(topic)
        script_text = "\n\n".join(s["narration"] for s in scenes)
        (out_dir / "script.txt").write_text(script_text, encoding="utf-8")

        image_paths: list[Path] = []
        image_urls: list[str] = []
        total = len(scenes)
        for i, scene in enumerate(scenes, start=1):
            pct = 15 + int((i - 1) / total * 55)
            _set_status(
                "running",
                f"Generating image {i}/{total} with sd-cli FLUX...",
                pct,
                topic=topic,
                script=script_text,
                images=list(image_urls),
            )
            img_path = out_dir / f"scene_{i}.png"
            _generate_image(scene["image_prompt"], img_path)
            image_paths.append(img_path)
            image_urls.append(f"/outputs/{slug}/scene_{i}.png")

        _set_status(
            "running",
            "Generating voiceover with edge-tts...",
            75,
            topic=topic,
            script=script_text,
            images=image_urls,
        )
        audio_path = out_dir / "voiceover.mp3"
        _generate_voiceover(script_text, audio_path)

        _set_status(
            "running",
            "Assembling vertical 9:16 video with ffmpeg...",
            90,
            topic=topic,
            script=script_text,
            images=image_urls,
        )
        video_path = out_dir / "video.mp4"
        _assemble_video(image_paths, audio_path, video_path, topic)

        video_url = f"/outputs/{slug}/video.mp4"
        _set_status(
            "done",
            "Complete",
            100,
            topic=topic,
            video_path=video_url,
            script=script_text,
            images=image_urls,
        )
        return {
            "video_path": video_url,
            "script": script_text,
            "images": image_urls,
        }
    except Exception as exc:
        _set_status("error", f"Failed: {exc}", 0, topic=topic, error=str(exc))
        raise


@app.get("/")
def serve_frontend() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/status")
def get_status() -> dict[str, Any]:
    return status_state


@app.get("/outputs")
def list_outputs() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not OUTPUTS_DIR.exists():
        return items
    for entry in sorted(OUTPUTS_DIR.iterdir()):
        video_file = entry / "video.mp4"
        if entry.is_dir() and video_file.exists():
            script_file = entry / "script.txt"
            script = script_file.read_text(encoding="utf-8") if script_file.exists() else ""
            imgs = sorted(f"/outputs/{entry.name}/{p.name}" for p in entry.glob("scene_*.png"))
            items.append(
                {
                    "slug": entry.name,
                    "video_path": f"/outputs/{entry.name}/video.mp4",
                    "script": script,
                    "images": imgs,
                }
            )
    return items


@app.post("/generate")
async def generate_short(req: GenerateRequest) -> dict[str, Any]:
    topic = req.topic.strip()
    if not topic:
        raise HTTPException(status_code=400, detail="Topic must not be empty")
    if status_state["state"] == "running":
        raise HTTPException(status_code=409, detail="A generation job is already running")
    try:
        return await asyncio.to_thread(_run_pipeline, topic)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
