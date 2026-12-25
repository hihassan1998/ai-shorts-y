import asyncio
import json
import re
import subprocess
import threading
import urllib.request
from pathlib import Path
from typing import Any

import edge_tts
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

OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Shorts Studio")
app.mount("/outputs", StaticFiles(directory=str(OUTPUTS_DIR)), name="outputs")

cancel_event = threading.Event()
proc_lock = threading.Lock()
current_proc: subprocess.Popen[str] | None = None

status_state: dict[str, Any] = {
    "state": "idle",
    "step": "Idle",
    "progress": 0,
    "topic": "",
    "slug": "",
    "video_path": None,
    "script": None,
    "images": [],
    "error": None,
}


class GenerateRequest(BaseModel):
    topic: str
    context: str = ""


class SceneItem(BaseModel):
    narration: str
    image_prompt: str


class ProjectUpdateRequest(BaseModel):
    topic: str | None = None
    context: str = ""
    scenes: list[SceneItem]


class RegenerateRequest(BaseModel):
    mode: str = "video_only"  # "video_only" | "images_and_video" | "full"


class GenerationCancelled(Exception):
    pass


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "short"


def _set_status(
    state: str,
    step: str,
    progress: int,
    topic: str = "",
    slug: str = "",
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
            "slug": slug,
            "video_path": video_path,
            "script": script,
            "images": images if images is not None else [],
            "error": error,
        }
    )


def _check_cancelled() -> None:
    if cancel_event.is_set():
        raise GenerationCancelled("Stopped by user")


def _run_cancellable(cmd: list[str]) -> str:
    global current_proc
    _check_cancelled()
    with proc_lock:
        if cancel_event.is_set():
            raise GenerationCancelled("Stopped by user")
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        current_proc = proc

    try:
        stdout, _ = proc.communicate()
        if cancel_event.is_set():
            raise GenerationCancelled("Stopped by user")
        if proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout)
        return stdout or ""
    finally:
        with proc_lock:
            if current_proc is proc:
                current_proc = None


def _generate_script_with_ollama(topic: str, context: str = "") -> list[dict[str, str]]:
    _check_cancelled()
    ctx_block = f"\nChannel / Style Context: {context.strip()}\n" if context.strip() else ""
    prompt = (
        f"Write a punchy 5-scene YouTube Short script about: {topic}\n"
        f"{ctx_block}"
        "Return ONLY valid JSON with a \"scenes\" array of exactly 5 objects. "
        "Scene 1 must be a strong 1-sentence hook. Each object must have:\n"
        "- \"narration\": 1 short, engaging spoken sentence (10-18 words).\n"
        "- \"image_prompt\": a vivid vertical cinematic visual description "
        "(subject, lighting, camera angle, atmosphere) with no text or words in the image."
    )
    payload = json.dumps(
        {
            "model": "qwen3:8b",
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "think": False,
            "keep_alive": 0,
            "options": {"num_predict": 1200},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:11434/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    _check_cancelled()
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

    return [
        {
            "narration": f"Here is the fascinating science behind {topic}.",
            "image_prompt": f"Cinematic vertical visualization of {topic}, dramatic lighting",
        }
    ]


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
    _run_cancellable(cmd)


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
    out = _run_cancellable(cmd)
    return max(float(out.strip()), 1.5)


async def _tts_scene_async(text: str, mp3_path: Path) -> list[dict[str, Any]]:
    comm = edge_tts.Communicate(text, "en-US-AriaNeural", boundary="WordBoundary")
    words: list[dict[str, Any]] = []
    with mp3_path.open("wb") as f:
        async for chunk in comm.stream():
            if cancel_event.is_set():
                raise GenerationCancelled("Stopped by user")
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start_s = chunk["offset"] / 10_000_000.0
                dur_s = chunk["duration"] / 10_000_000.0
                words.append({"text": chunk["text"], "start": start_s, "end": start_s + dur_s})
    return words


def _fmt_ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec - int(sec)) * 100))
    if cs >= 100:
        s += 1
        cs = 0
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _write_ass_captions(all_words: list[dict[str, Any]], ass_path: Path) -> bool:
    if not all_words:
        return False

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "WrapStyle: 2\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,DejaVu Sans,74,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,"
        "-1,0,0,0,100,100,0,0,1,5,2,2,60,60,310,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    events: list[str] = []
    chunk: list[dict[str, Any]] = []
    for w in all_words:
        chunk.append(w)
        ends_sentence = w["text"].endswith((".", "!", "?", ","))
        if len(chunk) >= 3 or ends_sentence:
            start = chunk[0]["start"]
            end = max(chunk[-1]["end"], start + 0.25)
            phrase = " ".join(item["text"] for item in chunk).upper()
            events.append(
                f"Dialogue: 0,{_fmt_ass_time(start)},{_fmt_ass_time(end)},Default,,0,0,0,,{phrase}"
            )
            chunk = []
    if chunk:
        start = chunk[0]["start"]
        end = max(chunk[-1]["end"], start + 0.25)
        phrase = " ".join(item["text"] for item in chunk).upper()
        events.append(
            f"Dialogue: 0,{_fmt_ass_time(start)},{_fmt_ass_time(end)},Default,,0,0,0,,{phrase}"
        )

    ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return True


def _generate_per_scene_audio(
    scenes: list[dict[str, str]],
    out_dir: Path,
) -> tuple[list[float], Path, Path]:
    scene_durations: list[float] = []
    scene_audio_files: list[Path] = []
    all_words: list[dict[str, Any]] = []
    offset = 0.0

    for idx, scene in enumerate(scenes, start=1):
        _check_cancelled()
        mp3_path = out_dir / f"scene_{idx}.mp3"
        words = asyncio.run(_tts_scene_async(scene["narration"], mp3_path))
        dur = _get_audio_duration(mp3_path)
        for w in words:
            all_words.append(
                {
                    "text": w["text"],
                    "start": w["start"] + offset,
                    "end": w["end"] + offset,
                }
            )
        offset += dur
        scene_durations.append(dur)
        scene_audio_files.append(mp3_path)

    concat_list = out_dir / "audio_concat.txt"
    concat_list.write_text(
        "\n".join(f"file '{p.name}'" for p in scene_audio_files) + "\n",
        encoding="utf-8",
    )
    voiceover_path = out_dir / "voiceover.mp3"
    _run_cancellable(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-c:a",
            "libmp3lame",
            "-q:a",
            "2",
            str(voiceover_path),
        ]
    )

    ass_path = out_dir / "captions.ass"
    _write_ass_captions(all_words, ass_path)
    return scene_durations, voiceover_path, ass_path


def _assemble_video(
    image_paths: list[Path],
    scene_durations: list[float],
    audio_path: Path,
    ass_path: Path,
    output_video: Path,
) -> None:
    n = len(image_paths)
    fade_dur = 0.30 if n > 1 else 0.0
    fps = 30

    inputs: list[str] = []
    filter_parts: list[str] = []
    clip_durations: list[float] = []

    for idx, (img, dur) in enumerate(zip(image_paths, scene_durations)):
        inputs.extend(["-i", str(img)])
        # Add fade overlap on all clips except the last so total length matches voiceover
        c_dur = dur + (fade_dur if idx < n - 1 else 0.0)
        clip_durations.append(c_dur)
        frames = max(int(round(c_dur * fps)), fps)

        mode = idx % 3
        if mode == 0:
            zp = "z='min(zoom+0.0012,1.16)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
        elif mode == 1:
            zp = "z='if(lte(zoom,1.0),1.16,max(1.001,zoom-0.0012))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
        else:
            zp = f"z='1.12':x='(iw-iw/zoom)*on/{frames}':y='ih/2-(ih/zoom/2)'"

        filter_parts.append(
            f"[{idx}:v]scale=1080:1920:force_original_aspect_ratio=increase,"
            f"crop=1080:1920,"
            f"zoompan={zp}:d={frames}:s=1080x1920:fps={fps},"
            f"eq=contrast=1.05:saturation=1.10,vignette=PI/5,"
            f"format=yuv420p,setsar=1[v{idx}]"
        )

    transitions = ["fade", "smoothleft", "wipeup", "dissolve", "smoothright"]
    if n == 1:
        last_label = "[v0]"
    else:
        prev = "[v0]"
        offset = clip_durations[0] - fade_dur
        for idx in range(1, n):
            tr = transitions[(idx - 1) % len(transitions)]
            out_lbl = f"[xf{idx}]"
            filter_parts.append(
                f"{prev}[v{idx}]xfade=transition={tr}:duration={fade_dur:.2f}:offset={offset:.3f}{out_lbl}"
            )
            prev = out_lbl
            offset += clip_durations[idx] - fade_dur
        last_label = prev

    if ass_path.exists():
        escaped_ass = str(ass_path).replace("\\", "/").replace(":", r"\:")
        filter_parts.append(f"{last_label}ass='{escaped_ass}'[vout]")
    else:
        filter_parts.append(f"{last_label}null[vout]")

    cmd = [
        "ffmpeg",
        "-y",
        *inputs,
        "-i",
        str(audio_path),
        "-filter_complex",
        ";".join(filter_parts),
        "-map",
        "[vout]",
        "-map",
        f"{n}:a",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(output_video),
    ]
    _run_cancellable(cmd)


def _save_project_files(out_dir: Path, topic: str, context: str, scenes: list[dict[str, str]]) -> str:
    script_text = "\n\n".join(s["narration"] for s in scenes)
    (out_dir / "topic.txt").write_text(topic, encoding="utf-8")
    (out_dir / "context.txt").write_text(context, encoding="utf-8")
    (out_dir / "scenes.json").write_text(json.dumps(scenes, indent=2), encoding="utf-8")
    (out_dir / "script.txt").write_text(script_text, encoding="utf-8")
    return script_text


def _load_project(slug: str) -> dict[str, Any]:
    out_dir = OUTPUTS_DIR / slug
    if not out_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    topic = (out_dir / "topic.txt").read_text(encoding="utf-8") if (out_dir / "topic.txt").exists() else slug.replace("-", " ")
    context = (out_dir / "context.txt").read_text(encoding="utf-8") if (out_dir / "context.txt").exists() else ""
    script = (out_dir / "script.txt").read_text(encoding="utf-8") if (out_dir / "script.txt").exists() else ""
    scenes: list[dict[str, str]] = []
    if (out_dir / "scenes.json").exists():
        try:
            scenes = json.loads((out_dir / "scenes.json").read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            scenes = []
    imgs = sorted(f"/outputs/{slug}/{p.name}" for p in out_dir.glob("scene_*.png"))
    video_path = f"/outputs/{slug}/video.mp4" if (out_dir / "video.mp4").exists() else None
    return {
        "slug": slug,
        "topic": topic,
        "context": context,
        "scenes": scenes,
        "script": script,
        "images": imgs,
        "video_path": video_path,
    }


def _execute_pipeline(
    slug: str,
    topic: str,
    context: str,
    run_script: bool,
    run_images: bool,
    single_scene_idx: int | None = None,
) -> dict[str, Any]:
    cancel_event.clear()
    out_dir = OUTPUTS_DIR / slug
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        if run_script:
            _set_status("running", "Generating 5-scene script with Ollama (qwen3:8b)...", 10, topic=topic, slug=slug)
            scenes = _generate_script_with_ollama(topic, context)
            script_text = _save_project_files(out_dir, topic, context, scenes)
        else:
            proj = _load_project(slug)
            scenes = proj["scenes"]
            if not scenes:
                raise ValueError("No scenes found to regenerate from")
            script_text = _save_project_files(out_dir, topic, context, scenes)

        image_paths: list[Path] = []
        image_urls: list[str] = []
        total = len(scenes)

        if single_scene_idx is not None:
            if not (1 <= single_scene_idx <= total):
                raise ValueError(f"Scene index {single_scene_idx} out of range 1..{total}")
            _set_status(
                "running",
                f"Regenerating scene {single_scene_idx}/{total} image...",
                35,
                topic=topic,
                slug=slug,
                script=script_text,
            )
            _generate_image(scenes[single_scene_idx - 1]["image_prompt"], out_dir / f"scene_{single_scene_idx}.png")
            for i in range(1, total + 1):
                p = out_dir / f"scene_{i}.png"
                if p.exists():
                    image_paths.append(p)
                    image_urls.append(f"/outputs/{slug}/scene_{i}.png")
        elif run_images:
            for old in out_dir.glob("scene_*.png"):
                old.unlink(missing_ok=True)
            for i, scene in enumerate(scenes, start=1):
                _check_cancelled()
                pct = 15 + int((i - 1) / total * 55)
                _set_status(
                    "running",
                    f"Generating image {i}/{total} (512x896) with sd-cli FLUX...",
                    pct,
                    topic=topic,
                    slug=slug,
                    script=script_text,
                    images=list(image_urls),
                )
                img_path = out_dir / f"scene_{i}.png"
                _generate_image(scene["image_prompt"], img_path)
                image_paths.append(img_path)
                image_urls.append(f"/outputs/{slug}/scene_{i}.png")
        else:
            for i in range(1, total + 1):
                p = out_dir / f"scene_{i}.png"
                if p.exists():
                    image_paths.append(p)
                    image_urls.append(f"/outputs/{slug}/scene_{i}.png")
            if len(image_paths) != total:
                raise ValueError("Missing scene images; regenerate images first")

        _check_cancelled()
        _set_status(
            "running",
            "Generating per-scene voiceover & word-synced captions...",
            75,
            topic=topic,
            slug=slug,
            script=script_text,
            images=image_urls,
        )
        scene_durations, audio_path, ass_path = _generate_per_scene_audio(scenes, out_dir)

        _check_cancelled()
        _set_status(
            "running",
            "Rendering 9:16 Short (synced scenes + Ken Burns + transitions + captions)...",
            90,
            topic=topic,
            slug=slug,
            script=script_text,
            images=image_urls,
        )
        video_path = out_dir / "video.mp4"
        _assemble_video(image_paths, scene_durations, audio_path, ass_path, video_path)

        video_url = f"/outputs/{slug}/video.mp4"
        _set_status(
            "done",
            "Complete",
            100,
            topic=topic,
            slug=slug,
            video_path=video_url,
            script=script_text,
            images=image_urls,
        )
        return {
            "slug": slug,
            "topic": topic,
            "context": context,
            "scenes": scenes,
            "video_path": video_url,
            "script": script_text,
            "images": image_urls,
        }
    except GenerationCancelled:
        _set_status("stopped", "Stopped by user", 0, topic=topic, slug=slug)
        raise
    except Exception as exc:
        _set_status("error", f"Failed: {exc}", 0, topic=topic, slug=slug, error=str(exc))
        raise


@app.get("/")
def serve_frontend() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/status")
def get_status() -> dict[str, Any]:
    return status_state


@app.post("/stop")
def stop_generation() -> dict[str, Any]:
    cancel_event.set()
    with proc_lock:
        if current_proc is not None and current_proc.poll() is None:
            current_proc.terminate()
            try:
                current_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                current_proc.kill()
    _set_status("stopped", "Stopped by user", 0, topic=status_state.get("topic", ""), slug=status_state.get("slug", ""))
    return {"stopped": True}


@app.get("/outputs")
def list_outputs() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not OUTPUTS_DIR.exists():
        return items
    for entry in sorted(OUTPUTS_DIR.iterdir()):
        if entry.is_dir() and ((entry / "video.mp4").exists() or (entry / "scenes.json").exists()):
            items.append(_load_project(entry.name))
    return items


@app.get("/outputs/{slug}/project")
def get_project(slug: str) -> dict[str, Any]:
    return _load_project(slug)


@app.put("/outputs/{slug}/project")
def update_project(slug: str, req: ProjectUpdateRequest) -> dict[str, Any]:
    out_dir = OUTPUTS_DIR / slug
    if not out_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    existing = _load_project(slug)
    topic = req.topic.strip() if req.topic else existing["topic"]
    scenes = [{"narration": s.narration.strip(), "image_prompt": s.image_prompt.strip()} for s in req.scenes if s.narration.strip()]
    if not scenes:
        raise HTTPException(status_code=400, detail="At least one scene with narration is required")
    _save_project_files(out_dir, topic, req.context, scenes)
    return _load_project(slug)


@app.post("/outputs/{slug}/scenes/{idx}/regenerate")
async def regenerate_single_scene(slug: str, idx: int) -> dict[str, Any]:
    if status_state["state"] == "running":
        raise HTTPException(status_code=409, detail="A generation job is already running")
    proj = _load_project(slug)
    try:
        return await asyncio.to_thread(
            _execute_pipeline, slug, proj["topic"], proj["context"], False, False, idx
        )
    except GenerationCancelled:
        raise HTTPException(status_code=499, detail="Generation stopped by user")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/outputs/{slug}/regenerate")
async def regenerate_project(slug: str, req: RegenerateRequest) -> dict[str, Any]:
    if status_state["state"] == "running":
        raise HTTPException(status_code=409, detail="A generation job is already running")
    proj = _load_project(slug)
    mode = req.mode
    run_script = mode == "full"
    run_images = mode in ("images_and_video", "full")
    try:
        return await asyncio.to_thread(
            _execute_pipeline, slug, proj["topic"], proj["context"], run_script, run_images
        )
    except GenerationCancelled:
        raise HTTPException(status_code=499, detail="Generation stopped by user")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/generate")
async def generate_short(req: GenerateRequest) -> dict[str, Any]:
    topic = req.topic.strip()
    if not topic:
        raise HTTPException(status_code=400, detail="Topic must not be empty")
    if status_state["state"] == "running":
        raise HTTPException(status_code=409, detail="A generation job is already running")
    slug = _slugify(topic)
    try:
        return await asyncio.to_thread(_execute_pipeline, slug, topic, req.context, True, True)
    except GenerationCancelled:
        raise HTTPException(status_code=499, detail="Generation stopped by user")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
