import asyncio
import json
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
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

cancel_event = threading.Event()
proc_lock = threading.Lock()
current_proc: subprocess.Popen[str] | None = None

jobs: dict[str, dict[str, Any]] = {}

status_state: dict[str, Any] = {
    "state": "idle",
    "step": "Idle",
    "progress": 0,
    "started_at": None,
    "topic": "",
    "slug": "",
    "video_path": None,
    "script": None,
    "images": [],
    "error": None,
}


IMAGE_SIZES: dict[str, tuple[int, int]] = {
    "fast": (448, 768),
    "hd": (512, 896),
}


class GenerateRequest(BaseModel):
    topic: str = ""
    context: str = ""
    input_mode: str = "title"  # "title" | "context"
    scene_count: int = 8
    image_size: str = "fast"


class GenerateFromTextRequest(BaseModel):
    source_text: str = ""
    tone: str = ""
    your_take: str = ""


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
    if state == "running":
        if status_state.get("state") != "running" or not status_state.get("started_at"):
            started_at = time.time()
        else:
            started_at = status_state.get("started_at")
    else:
        started_at = status_state.get("started_at")
    status_state.update(
        {
            "state": state,
            "step": step,
            "progress": progress,
            "started_at": started_at,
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


def _set_job_status(job_id: str, **fields: Any) -> None:
    entry = jobs.setdefault(
        job_id,
        {
            "job_id": job_id,
            "state": "running",
            "step": "script",
            "message": "Starting...",
            "progress": 0,
            "started_at": time.time(),
            "video_path": None,
            "script": None,
            "scenes": [],
            "images": [],
            "warnings": [],
            "error": None,
            "stderr": None,
        },
    )
    entry.update(fields)


def _run_cancellable(cmd: list[str], cwd: Path | None = None) -> str:
    global current_proc
    _check_cancelled()
    with proc_lock:
        if cancel_event.is_set():
            raise GenerationCancelled("Stopped by user")
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        current_proc = proc

    try:
        stdout, stderr = proc.communicate()
        if cancel_event.is_set():
            raise GenerationCancelled("Stopped by user")
        if proc.returncode != 0:
            err_detail = (stderr or stdout or "").strip()
            raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout, stderr=err_detail)
        return stdout or ""
    finally:
        with proc_lock:
            if current_proc is proc:
                current_proc = None


def _clamp_scene_count(count: int) -> int:
    return max(4, min(12, int(count)))


def _resolve_image_size(image_size: str) -> tuple[str, int, int]:
    key = image_size if image_size in IMAGE_SIZES else "fast"
    w, h = IMAGE_SIZES[key]
    return key, w, h


def _scene_num(path: Path) -> int:
    m = re.search(r"(\d+)", path.stem)
    return int(m.group(1)) if m else 0


def _default_youtube_metadata(
    topic: str,
    context: str,
    scenes: list[dict[str, str]],
) -> dict[str, Any]:
    clean_topic = topic.strip().rstrip("?!.")
    title_case = clean_topic.title()
    summary = " ".join(s["narration"] for s in scenes[:2]).strip() or f"Discover the science and story behind {clean_topic}."
    ctx_note = f" Style/Mood: {context.strip()}." if context.strip() else ""
    keywords = [w.lower() for w in re.findall(r"[a-zA-Z0-9]+", clean_topic) if len(w) > 2]
    tags_list = list(dict.fromkeys([*keywords, "shorts", "youtubeshorts", "facts", "science", "explained", "didyouknow", "viral"]))
    hashtags = " ".join(f"#{t}" for t in tags_list[:5])
    return {
        "titles": [
            f"{title_case}? #Shorts",
            f"The Real Reason Behind {title_case} #Shorts",
            f"You Didn't Know This About {title_case}! #Shorts",
        ],
        "description": f"{summary}\n\n{hashtags}",
        "tags": ", ".join(tags_list[:12]),
        "thumbnail_prompt": (
            f"Create a high-contrast 9:16 vertical YouTube Shorts thumbnail about \"{clean_topic}\". "
            f"Dramatic, eye-catching focal subject with vivid cinematic lighting and depth.{ctx_note} "
            f"Place huge, ultra-bold stacked vertical title text reading \"{title_case.upper()}\" "
            "in the upper-center with bright white and yellow letters, thick black outline, and subtle glow. "
            "Clean composition, mobile-readable, no clutter, no watermarks."
        ),
    }


def _normalize_youtube_metadata(
    raw_yt: Any,
    topic: str,
    context: str,
    scenes: list[dict[str, str]],
) -> dict[str, Any]:
    fallback = _default_youtube_metadata(topic, context, scenes)
    if not isinstance(raw_yt, dict):
        return fallback
    titles = raw_yt.get("titles")
    if isinstance(titles, list):
        clean_titles = [str(t).strip() for t in titles if str(t).strip()][:3]
    else:
        clean_titles = []
    if not clean_titles:
        clean_titles = fallback["titles"]
    description = str(raw_yt.get("description") or "").strip() or fallback["description"]
    tags_val = raw_yt.get("tags")
    if isinstance(tags_val, list):
        tags = ", ".join(str(t).strip() for t in tags_val if str(t).strip())
    else:
        tags = str(tags_val or "").strip()
    if not tags:
        tags = fallback["tags"]
    thumb = str(raw_yt.get("thumbnail_prompt") or "").strip() or fallback["thumbnail_prompt"]
    return {
        "titles": clean_titles,
        "description": description,
        "tags": tags,
        "thumbnail_prompt": thumb,
    }


def _call_ollama_script(
    topic: str,
    context: str,
    scene_count: int,
    keep_alive: str | int,
    extra_instruction: str = "",
) -> dict[str, Any]:
    if topic.strip():
        subject_line = f"Write a fast-paced {scene_count}-scene YouTube Short script and YouTube upload pack about: {topic.strip()}\n"
        ctx_block = f"\nChannel / Style Context: {context.strip()}\n" if context.strip() else ""
    else:
        subject_line = (
            f"Write a fast-paced {scene_count}-scene YouTube Short script and YouTube upload pack "
            f"expressing and unpacking the following creator thought/context:\n\"{context.strip()}\"\n"
        )
        ctx_block = ""
    extra_block = f"\n{extra_instruction}\n" if extra_instruction else ""
    prompt = (
        f"{subject_line}"
        f"{ctx_block}{extra_block}"
        f"Return ONLY valid JSON with two keys:\n"
        f"1. \"scenes\": an array of EXACTLY {scene_count} objects (do NOT return fewer than {scene_count}). "
        "Scene 1 must be a strong hook. Each object must have:\n"
        "   - \"narration\": 1 short, punchy spoken sentence (8-14 words).\n"
        "   - \"image_prompt\": a vivid vertical cinematic visual description "
        "(subject, lighting, camera angle, atmosphere) with no text or words in the image.\n"
        "2. \"youtube\": an object with:\n"
        "   - \"titles\": array of 3 catchy YouTube Shorts titles (under 60 chars, include #Shorts).\n"
        "   - \"description\": 2-3 short lines summarizing the video plus 4-6 relevant hashtags.\n"
        "   - \"tags\": comma-separated string of 8-12 SEO tags.\n"
        "   - \"thumbnail_prompt\": a short, ready-to-paste Gemini prompt to generate a vertical 9:16 "
        "YouTube Shorts thumbnail tailored to this video's topic/style, explicitly asking for HUGE BOLD "
        "STACKED VERTICAL title text of the video title with high contrast and no clutter."
    )
    payload = json.dumps(
        {
            "model": "qwen3:8b",
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "think": False,
            "keep_alive": keep_alive,
            "options": {"num_predict": 2200},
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
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def _generate_script_with_ollama(
    topic: str,
    context: str = "",
    scene_count: int = 8,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    _check_cancelled()
    target = _clamp_scene_count(scene_count)

    best_scenes: list[dict[str, str]] = []
    best_yt: Any = None

    for attempt in range(2):
        _check_cancelled()
        keep_alive: str | int = "1m" if attempt == 0 else 0
        extra = ""
        if attempt == 1:
            extra = (
                f"CRITICAL: Your previous attempt returned only {len(best_scenes)} scenes. "
                f"You MUST include EXACTLY {target} items in the \"scenes\" array."
            )
        parsed = _call_ollama_script(topic, context, target, keep_alive=keep_alive, extra_instruction=extra)
        raw_scenes = parsed.get("scenes", [])
        normalized: list[dict[str, str]] = []
        if isinstance(raw_scenes, list):
            for s in raw_scenes[:target]:
                if not isinstance(s, dict):
                    continue
                narr = str(s.get("narration", "")).strip()
                img_p = str(s.get("image_prompt", "")).strip()
                if narr:
                    normalized.append(
                        {
                            "narration": narr,
                            "image_prompt": img_p or f"Cinematic vertical scene about {topic}",
                        }
                    )
        if len(normalized) >= len(best_scenes):
            best_scenes = normalized
            if parsed.get("youtube"):
                best_yt = parsed.get("youtube")
        if len(best_scenes) >= target:
            break

    # Explicitly unload Ollama after attempt 0 succeeded so unified memory is free for sd-cli
    if len(best_scenes) >= target:
        try:
            unload_payload = json.dumps({"model": "qwen3:8b", "keep_alive": 0}).encode("utf-8")
            unload_req = urllib.request.Request(
                "http://127.0.0.1:11434/api/generate",
                data=unload_payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(unload_req, timeout=15):
                pass
        except Exception:
            pass

    if not best_scenes:
        best_scenes = [
            {
                "narration": f"Here is the fascinating science behind {topic}.",
                "image_prompt": f"Cinematic vertical visualization of {topic}, dramatic lighting",
            }
        ]

    youtube_meta = _normalize_youtube_metadata(best_yt, topic, context, best_scenes)
    return best_scenes, youtube_meta


def _generate_image(prompt: str, out_path: Path, width: int = 448, height: int = 768) -> None:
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
        str(width),
        "-H",
        str(height),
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

    for old_mp3 in out_dir.glob("scene_*.mp3"):
        old_mp3.unlink(missing_ok=True)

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
    fade_dur = 0.25 if n > 1 else 0.0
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


def _save_project_files(
    out_dir: Path,
    topic: str,
    context: str,
    scenes: list[dict[str, str]],
    youtube: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
) -> str:
    script_text = "\n\n".join(s["narration"] for s in scenes)
    (out_dir / "topic.txt").write_text(topic, encoding="utf-8")
    (out_dir / "context.txt").write_text(context, encoding="utf-8")
    (out_dir / "scenes.json").write_text(json.dumps(scenes, indent=2), encoding="utf-8")
    (out_dir / "script.txt").write_text(script_text, encoding="utf-8")
    if youtube is not None:
        (out_dir / "youtube.json").write_text(json.dumps(youtube, indent=2), encoding="utf-8")
    if settings is not None:
        (out_dir / "settings.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")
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
    youtube: dict[str, Any] | None = None
    if (out_dir / "youtube.json").exists():
        try:
            youtube = json.loads((out_dir / "youtube.json").read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            youtube = None
    if youtube is None:
        youtube = _default_youtube_metadata(topic, context, scenes)
    settings: dict[str, Any] = {"scene_count": len(scenes) or 8, "image_size": "fast"}
    if (out_dir / "settings.json").exists():
        try:
            loaded_settings = json.loads((out_dir / "settings.json").read_text(encoding="utf-8"))
            if isinstance(loaded_settings, dict):
                settings.update(loaded_settings)
        except json.JSONDecodeError:
            pass
    img_files = sorted(out_dir.glob("scene_*.png"), key=_scene_num)
    imgs = [f"/outputs/{slug}/{p.name}" for p in img_files]
    if (out_dir / "video.mp4").exists():
        video_path = f"/outputs/{slug}/video.mp4"
    elif (out_dir / "final.mp4").exists():
        video_path = f"/outputs/{slug}/final.mp4"
    else:
        video_path = None
    return {
        "slug": slug,
        "topic": topic,
        "context": context,
        "scenes": scenes,
        "script": script,
        "images": imgs,
        "video_path": video_path,
        "youtube": youtube,
        "settings": settings,
    }


def _execute_pipeline(
    slug: str,
    topic: str,
    context: str,
    run_script: bool,
    run_images: bool,
    single_scene_idx: int | None = None,
    scene_count: int = 8,
    image_size: str = "fast",
) -> dict[str, Any]:
    cancel_event.clear()
    out_dir = OUTPUTS_DIR / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    size_key, img_w, img_h = _resolve_image_size(image_size)
    target_scenes = _clamp_scene_count(scene_count)

    try:
        if run_script:
            _set_status(
                "running",
                f"Generating {target_scenes}-scene script & YouTube pack with Ollama (qwen3:8b)...",
                10,
                topic=topic,
                slug=slug,
            )
            scenes, youtube_meta = _generate_script_with_ollama(topic, context, target_scenes)
            settings = {"scene_count": len(scenes), "image_size": size_key}
            script_text = _save_project_files(out_dir, topic, context, scenes, youtube=youtube_meta, settings=settings)
        else:
            proj = _load_project(slug)
            scenes = proj["scenes"]
            if not scenes:
                raise ValueError("No scenes found to regenerate from")
            youtube_meta = proj["youtube"]
            settings = proj["settings"]
            size_key, img_w, img_h = _resolve_image_size(settings.get("image_size", size_key))
            script_text = _save_project_files(out_dir, topic, context, scenes, youtube=youtube_meta, settings=settings)

        image_paths: list[Path] = []
        image_urls: list[str] = []
        total = len(scenes)

        if single_scene_idx is not None:
            if not (1 <= single_scene_idx <= total):
                raise ValueError(f"Scene index {single_scene_idx} out of range 1..{total}")
            _set_status(
                "running",
                f"Regenerating scene {single_scene_idx}/{total} image ({img_w}x{img_h})...",
                35,
                topic=topic,
                slug=slug,
                script=script_text,
            )
            _generate_image(
                scenes[single_scene_idx - 1]["image_prompt"],
                out_dir / f"scene_{single_scene_idx}.png",
                width=img_w,
                height=img_h,
            )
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
                    f"Generating image {i}/{total} ({img_w}x{img_h}) with sd-cli FLUX...",
                    pct,
                    topic=topic,
                    slug=slug,
                    script=script_text,
                    images=list(image_urls),
                )
                img_path = out_dir / f"scene_{i}.png"
                _generate_image(scene["image_prompt"], img_path, width=img_w, height=img_h)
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
        shutil.copy2(video_path, out_dir / "final.mp4")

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
            "youtube": youtube_meta,
            "settings": settings,
        }
    except GenerationCancelled:
        _set_status("stopped", "Stopped by user", 0, topic=topic, slug=slug)
        raise
    except Exception as exc:
        _set_status("error", f"Failed: {exc}", 0, topic=topic, slug=slug, error=str(exc))
        raise


BANNED_SOURCE_TERMS = [
    r"\breddit\b",
    r"\byoutube\b",
    r"\bcomment(?:\s+section)?s?\b",
    r"\bthreads?\b",
    r"\bposts?\b",
    r"\bforums?\b",
    r"\bsubreddits?\b",
    r"\bOP\b",
    r"(?:^|\s)u/\S*",
    r"(?:^|\s)r/\S*",
    r"\bAITA\b",
    r"\boriginal\s+poster\b",
    r"\baccording\s+to\b",
    r"\bsomeone\s+wrote\b",
    r"\ba\s+user\s+said\b",
]


def _anonymize_scenes(scenes: list[dict[str, str]]) -> tuple[list[dict[str, str]], list[str]]:
    warnings: list[str] = []
    cleaned: list[dict[str, str]] = []
    for idx, sc in enumerate(scenes, start=1):
        text = str(sc.get("text") or sc.get("narration") or "").strip()
        img_prompt = str(sc.get("image_prompt") or "").strip()
        for field_name, val in (("text", text), ("image_prompt", img_prompt)):
            updated = val
            for pat in BANNED_SOURCE_TERMS:
                if re.search(pat, updated, flags=re.IGNORECASE):
                    warnings.append(f"Scene {idx} {field_name}: stripped banned term matching {pat}")
                    updated = re.sub(pat, " ", updated, flags=re.IGNORECASE)
            updated = re.sub(r"\s{2,}", " ", updated).strip(" ,;:-")
            if field_name == "text":
                text = updated
            else:
                img_prompt = updated
        cleaned.append({"text": text, "narration": text, "image_prompt": img_prompt})
    return cleaned, warnings


def _call_ollama_from_text(source_text: str, tone: str, your_take: str, strict_retry: bool = False) -> str:
    tone_val = tone.strip() or "conversational, engaging"
    extra = "\nReturn ONLY raw JSON, no markdown." if strict_retry else ""
    prompt = f"""You are a Shorts scriptwriter. You are given a piece of human-written text
from somewhere online — it could be a forum post, a comment thread, a social
media reply, or a blog excerpt — plus the creator's personal take on it.

Your job is NOT to retell the source text. Your job is to make a video that
starts from the creator's take and uses the source text as evidence.

Rules:
- Scene 1: Open with the creator's take as a bold, provocative statement.
  Do NOT quote the source text.
- Scene 2: Briefly reference the situation in the source text as "the story"
  — one sentence max.
- Scene 3: Add a first-person line like "I've seen this before" or
  "This reminds me of..." (the creator's voice).
- Scenes 4-6: Unpack the debate/reactions, framed through the creator's take.
- Scene 7: A counter-argument or nuance that makes the take feel balanced.
- Scene 8: End with a question that asks viewers for THEIR take, not the
  source's question.

HARD CONSTRAINTS — never violate:
- Never mention the source of the text. Do not say "Reddit", "YouTube",
  "comment section", "thread", "post", "forum", "subreddit", "OP", "u/",
  "r/", "AITA", "original poster", or any platform name.
- Never quote the source text verbatim. Paraphrase only.
- Never include usernames, handles, or identifying details.
- Never say "according to", "someone wrote", "a user said", or similar.
- The video must read as the creator's original commentary, not a repost.

Source text: {source_text.strip()}
Creator's take: {your_take.strip()}
Tone: {tone_val}

Return a JSON object with three keys:
1. "title": a short, catchy 4-8 word YouTube Shorts title based on the creator's take (no platform names or banned words).
2. "scenes": a JSON array of exactly 8 objects: [{{"text": "...", "image_prompt": "..."}}].
   - 10-18 words per scene.
   - image_prompt: subject + lighting + camera angle + mood only. Never ask for text or words inside the image.
3. "youtube": an object with:
   - "titles": array of 3 catchy YouTube Shorts titles (under 60 chars, include #Shorts).
   - "description": 2-3 short lines summarizing the commentary plus 4-6 relevant hashtags.
   - "tags": comma-separated string of 8-12 SEO tags.
   - "thumbnail_prompt": a short, ready-to-paste Gemini prompt to generate a vertical 9:16 YouTube Shorts thumbnail tailored to this video's title and mood, explicitly asking for HUGE BOLD STACKED VERTICAL title text of the video title with high contrast and no clutter.{extra}"""
    payload = json.dumps(
        {
            "model": "qwen3:8b",
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "think": False,
            "keep_alive": 0 if strict_retry else "1m",
            "options": {"num_predict": 2400},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "http://localhost:11434/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("response", "").strip()


def _parse_from_text_payload(raw: str, your_take: str, tone: str) -> tuple[str, list[dict[str, str]], dict[str, Any]]:
    cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    parsed = json.loads(cleaned)

    raw_title = ""
    raw_yt: Any = None
    if isinstance(parsed, dict):
        raw_title = str(parsed.get("title") or "").strip()
        raw_yt = parsed.get("youtube")
        scenes_list = parsed.get("scenes")
    else:
        scenes_list = parsed

    if not isinstance(scenes_list, list) or not scenes_list:
        raise ValueError("Expected a non-empty scenes array")
    result: list[dict[str, str]] = []
    for item in scenes_list[:8]:
        if not isinstance(item, dict):
            continue
        txt = str(item.get("text") or item.get("narration") or "").strip()
        img_p = str(item.get("image_prompt") or "").strip()
        if txt:
            result.append({"text": txt, "narration": txt, "image_prompt": img_p or "Cinematic vertical scene, moody lighting"})
    if not result:
        raise ValueError("Parsed JSON contained no valid scene objects")

    fallback_title = " ".join(your_take.strip().split()[:7]).rstrip("?!.") or "Commentary Short"
    title = raw_title or fallback_title
    youtube_meta = _normalize_youtube_metadata(raw_yt, title, tone, result)
    return title, result, youtube_meta


def _generate_from_text_script(source_text: str, tone: str, your_take: str) -> tuple[str, list[dict[str, str]], dict[str, Any]]:
    raw = _call_ollama_from_text(source_text, tone, your_take, strict_retry=False)
    try:
        title, scenes, yt = _parse_from_text_payload(raw, your_take, tone)
    except Exception:
        raw_retry = _call_ollama_from_text(source_text, tone, your_take, strict_retry=True)
        title, scenes, yt = _parse_from_text_payload(raw_retry, your_take, tone)
    else:
        try:
            unload_req = urllib.request.Request(
                "http://localhost:11434/api/generate",
                data=json.dumps({"model": "qwen3:8b", "keep_alive": 0}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(unload_req, timeout=15):
                pass
        except Exception:
            pass
    return title, scenes, yt


async def _tts_full_async(text: str, mp3_path: Path) -> None:
    comm = edge_tts.Communicate(text, "en-US-AriaNeural")
    await comm.save(str(mp3_path))


def run_pipeline(scenes: list[dict[str, str]], job_id: str, status_job_id: str | None = None, topic_title: str = "") -> dict[str, Any]:
    out_dir = OUTPUTS_DIR / job_id
    out_dir.mkdir(parents=True, exist_ok=True)
    total = len(scenes)
    status_id = status_job_id or job_id

    normalized_scenes: list[dict[str, str]] = []
    for s in scenes:
        txt = str(s.get("text") or s.get("narration") or "").strip()
        img_p = str(s.get("image_prompt") or "").strip()
        normalized_scenes.append({"text": txt, "narration": txt, "image_prompt": img_p})

    joined_script = "\n\n".join(s["text"] for s in normalized_scenes if s["text"])
    (out_dir / "scenes.json").write_text(json.dumps(normalized_scenes, indent=2), encoding="utf-8")
    (out_dir / "script.txt").write_text(joined_script, encoding="utf-8")

    image_urls: list[str] = []
    for i, sc in enumerate(normalized_scenes, start=1):
        _check_cancelled()
        pct = 10 + int((i - 1) / total * 40)
        msg = f"Generating image {i}/{total} (512x512) with sd-cli FLUX..."
        _set_job_status(status_id, state="running", step=f"image_{i}", message=msg, progress=pct, script=joined_script, scenes=normalized_scenes, images=list(image_urls))
        _set_status("running", msg, pct, topic=topic_title, slug=job_id, script=joined_script, images=list(image_urls))

        img_path = out_dir / f"scene_{i}.png"
        _run_cancellable(
            [
                "bin/sd-cli",
                "--diffusion-model", "models/flux1-schnell-Q4_0.gguf",
                "--vae", "models/ae.safetensors",
                "--clip_l", "models/clip_l.safetensors",
                "--t5xxl", "models/t5xxl_fp16.safetensors",
                "-p", sc["image_prompt"],
                "-W", "512",
                "-H", "512",
                "--steps", "4",
                "-o", str(img_path),
            ],
            cwd=WORKSPACE_DIR,
        )
        image_urls.append(f"/outputs/{job_id}/scene_{i}.png")

    _check_cancelled()
    _set_job_status(status_id, state="running", step="voice", message="Generating per-scene voiceover & timed captions...", progress=52, images=image_urls)
    _set_status("running", "Generating per-scene voiceover & timed captions...", 52, topic=topic_title, slug=job_id, script=joined_script, images=image_urls)
    scene_durations, voiceover_path, ass_path = _generate_per_scene_audio(normalized_scenes, out_dir)
    voice_path = out_dir / "voice.mp3"
    shutil.copy2(voiceover_path, voice_path)

    clip_paths: list[Path] = []
    for i, dur in enumerate(scene_durations, start=1):
        _check_cancelled()
        pct = 60 + int((i - 1) / total * 22)
        msg = f"Rendering zoompan clip {i}/{total} ({dur:.1f}s)..."
        _set_job_status(status_id, state="running", step=f"clip_{i}", message=msg, progress=pct, images=image_urls)
        _set_status("running", msg, pct, topic=topic_title, slug=job_id, script=joined_script, images=image_urls)

        img_path = out_dir / f"scene_{i}.png"
        clip_path = out_dir / f"clip_{i}.mp4"
        frames = max(int(round(dur * 25)), 25)
        _run_cancellable(
            [
                "ffmpeg", "-y", "-loop", "1", "-i", str(img_path),
                "-vf", f"scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,zoompan=z='min(zoom+0.0025,1.5)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1080x1920:fps=25,trim=duration={dur:.3f},format=yuv420p",
                "-c:v", "libx264", "-preset", "fast", "-crf", "23", "-pix_fmt", "yuv420p",
                str(clip_path),
            ]
        )
        clip_paths.append(clip_path)

    _check_cancelled()
    _set_job_status(status_id, state="running", step="concat", message="Concatenating video clips...", progress=86)
    _set_status("running", "Concatenating video clips...", 86, topic=topic_title, slug=job_id, script=joined_script, images=image_urls)
    concat_file = out_dir / "clips_concat.txt"
    concat_file.write_text("\n".join(f"file '{p.name}'" for p in clip_paths) + "\n", encoding="utf-8")
    silent_video = out_dir / "video_silent.mp4"
    _run_cancellable(
        [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
            "-c", "copy", str(silent_video),
        ]
    )

    _check_cancelled()
    _set_job_status(status_id, state="running", step="mux", message="Muxing audio and burning captions...", progress=94)
    _set_status("running", "Muxing audio and burning captions...", 94, topic=topic_title, slug=job_id, script=joined_script, images=image_urls)
    final_path = out_dir / "final.mp4"
    if ass_path.exists():
        escaped_ass = str(ass_path).replace("\\", "/").replace(":", r"\:")
        mux_cmd = [
            "ffmpeg", "-y", "-i", str(silent_video), "-i", str(voice_path),
            "-vf", f"ass='{escaped_ass}'",
            "-c:v", "libx264", "-preset", "fast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(final_path),
        ]
    else:
        mux_cmd = [
            "ffmpeg", "-y", "-i", str(silent_video), "-i", str(voice_path),
            "-c:v", "copy", "-c:a", "aac", "-shortest", str(final_path),
        ]
    _run_cancellable(mux_cmd)

    video_url = f"/outputs/{job_id}/final.mp4"
    _set_job_status(
        status_id,
        state="done",
        step="done",
        message="Complete",
        progress=100,
        slug=job_id,
        topic=topic_title,
        video_path=video_url,
        script=joined_script,
        scenes=normalized_scenes,
        images=image_urls,
    )
    _set_status("done", "Complete", 100, topic=topic_title, slug=job_id, video_path=video_url, script=joined_script, images=image_urls)
    return {
        "job_id": status_id,
        "slug": job_id,
        "topic": topic_title,
        "video_path": video_url,
        "script": joined_script,
        "scenes": normalized_scenes,
        "images": image_urls,
    }


def _run_from_text_job(job_id: str, source_text: str, tone: str, your_take: str) -> None:
    cancel_event.clear()
    try:
        _set_job_status(job_id, state="running", step="script", message="Writing 8-scene commentary script, title & YouTube pack with Ollama...", progress=5)
        title, raw_scenes, youtube_meta = _generate_from_text_script(source_text, tone, your_take)
        scenes, warnings = _anonymize_scenes(raw_scenes)
        if warnings:
            _set_job_status(job_id, warnings=warnings)
        output_slug = _slugify(title)
        out_dir = OUTPUTS_DIR / output_slug
        out_dir.mkdir(parents=True, exist_ok=True)
        context_summary = f"{tone.strip()}\n{your_take.strip()}".strip()
        settings = {"scene_count": len(scenes), "image_size": "fast"}
        _save_project_files(out_dir, title, context_summary, scenes, youtube=youtube_meta, settings=settings)
        _set_job_status(job_id, slug=output_slug, topic=title, youtube=youtube_meta)
        run_pipeline(scenes, output_slug, status_job_id=job_id, topic_title=title)
    except subprocess.CalledProcessError as exc:
        err_msg = exc.stderr or exc.output or str(exc)
        _set_job_status(job_id, state="error", step="error", message=f"Subprocess failed: {err_msg}", error=err_msg, stderr=err_msg, progress=0)
    except GenerationCancelled:
        _set_job_status(job_id, state="stopped", step="stopped", message="Stopped by user", progress=0)
    except Exception as exc:
        _set_job_status(job_id, state="error", step="error", message=f"Failed: {exc}", error=str(exc), progress=0)


@app.get("/")
def serve_frontend() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/from-text")
def serve_from_text() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "from-text.html")


@app.get("/status")
def get_status() -> dict[str, Any]:
    return status_state


@app.get("/status/{job_id}")
def get_job_status(job_id: str) -> dict[str, Any]:
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    return jobs[job_id]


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


def _project_mtime(entry: Path) -> float:
    mtimes = [entry.stat().st_mtime]
    for name in ("final.mp4", "video.mp4", "scenes.json", "script.txt"):
        p = entry / name
        if p.exists():
            mtimes.append(p.stat().st_mtime)
    return max(mtimes)


@app.get("/outputs")
def list_outputs() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not OUTPUTS_DIR.exists():
        return items
    entries = [
        e for e in OUTPUTS_DIR.iterdir()
        if e.is_dir() and ((e / "video.mp4").exists() or (e / "final.mp4").exists() or (e / "scenes.json").exists())
    ]
    for entry in sorted(entries, key=_project_mtime, reverse=True):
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
    s = proj.get("settings") or {}
    try:
        return await asyncio.to_thread(
            _execute_pipeline,
            slug,
            proj["topic"],
            proj["context"],
            run_script,
            run_images,
            None,
            s.get("scene_count", len(proj["scenes"]) or 8),
            s.get("image_size", "fast"),
        )
    except GenerationCancelled:
        raise HTTPException(status_code=499, detail="Generation stopped by user")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _run_topic_generate(
    topic: str,
    context: str,
    scene_count: int,
    image_size: str,
    input_mode: str = "title",
) -> dict[str, Any]:
    cancel_event.clear()
    clean_topic = topic.strip()
    clean_context = context.strip()
    if input_mode == "context" or not clean_topic:
        seed_text = " ".join(clean_context.split()[:7])
        slug = _slugify(seed_text)
    else:
        slug = _slugify(clean_topic)

    out_dir = OUTPUTS_DIR / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    size_key, _, _ = _resolve_image_size(image_size)
    target_scenes = _clamp_scene_count(scene_count)

    display_topic = clean_topic or (" ".join(clean_context.split()[:8]) + ("..." if len(clean_context.split()) > 8 else ""))
    _set_status("running", f"Generating {target_scenes}-scene script & YouTube pack with Ollama...", 5, topic=display_topic, slug=slug)
    scenes, youtube_meta = _generate_script_with_ollama(clean_topic, clean_context, target_scenes)
    effective_topic = clean_topic or youtube_meta["titles"][0].replace("#Shorts", "").strip() or display_topic
    settings = {"scene_count": len(scenes), "image_size": size_key}
    _save_project_files(out_dir, effective_topic, clean_context, scenes, youtube=youtube_meta, settings=settings)

    result = run_pipeline(scenes, slug, topic_title=effective_topic)
    final_mp4 = out_dir / "final.mp4"
    if final_mp4.exists():
        shutil.copy2(final_mp4, out_dir / "video.mp4")

    return {
        "slug": slug,
        "topic": effective_topic,
        "context": clean_context,
        "scenes": scenes,
        "video_path": result["video_path"],
        "script": result["script"],
        "images": result["images"],
        "youtube": youtube_meta,
        "settings": settings,
    }


@app.post("/generate-from-text")
async def generate_from_text(req: GenerateFromTextRequest) -> dict[str, str]:
    source_text = req.source_text.strip()
    your_take = req.your_take.strip()
    if not source_text:
        raise HTTPException(status_code=400, detail="source_text is required and cannot be empty")
    if not your_take:
        raise HTTPException(status_code=400, detail="your_take is required and cannot be empty")

    job_id = f"text-{uuid.uuid4().hex[:8]}"
    _set_job_status(job_id, state="running", step="script", message="Queued script generation...", progress=2)
    asyncio.create_task(asyncio.to_thread(_run_from_text_job, job_id, source_text, req.tone, your_take))
    return {"job_id": job_id}


@app.post("/generate")
async def generate_short(req: GenerateRequest) -> dict[str, Any]:
    mode = "context" if req.input_mode == "context" else "title"
    topic = req.topic.strip()
    context = req.context.strip()
    if mode == "title" and not topic:
        raise HTTPException(status_code=400, detail="Topic must not be empty in Title mode")
    if mode == "context" and not context:
        raise HTTPException(status_code=400, detail="Context must not be empty in Context mode")
    if status_state["state"] == "running":
        raise HTTPException(status_code=409, detail="A generation job is already running")
    try:
        return await asyncio.to_thread(
            _run_topic_generate,
            topic,
            context,
            req.scene_count,
            req.image_size,
            mode,
        )
    except GenerationCancelled:
        raise HTTPException(status_code=499, detail="Generation stopped by user")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# Mount static outputs AFTER all /outputs/... API routes so PUT/POST routes are not shadowed
app.mount("/outputs", StaticFiles(directory=str(OUTPUTS_DIR)), name="outputs")
