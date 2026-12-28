#!/usr/bin/env python3
"""Render one 1080x1920 short with burned-in Arabic captions.

Runs on GitHub Actions (4 cores, free for public repos) because the Render free
instance (0.1 CPU) cannot encode video. Input is a job spec built by
backend/app/video.py, output is video.mp4.

Arabic is shaped with arabic-reshaper + python-bidi and drawn with Pillow, then
composited by ffmpeg. That way the captions come out right-to-left and properly
joined whatever the runner's libass/harfbuzz build happens to be.

Spec (abridged):
    {"job_id": "...", "release_tag": "...", "width": 1080, "height": 1920,
     "fps": 30, "audio_clips": ["https://.../narration.wav"],
     "scenes": [{"index": 0, "caption": "...", "image_url": "https://...",
                 "weight": 74}]}

The narration arrives as one take (the backend can only afford one Gemini TTS
request per video). Scene lengths come from the character weights, then snap to
the nearest real silence in the audio, so each caption sits on its own sentence.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from PIL import features as pil_features

try:  # Pillow wheels ship Raqm (harfbuzz + fribidi): native RTL shaping.
    HAS_RAQM = pil_features.check("raqm")
except Exception:  # noqa: BLE001
    HAS_RAQM = False

if not HAS_RAQM:  # only needed when the build cannot shape Arabic itself
    import arabic_reshaper
    from bidi.algorithm import get_display

UA = {"User-Agent": "MH-AI/1.0 (video render; +https://github.com/mhaieg2026/mh-ai)"}

# Bold Arabic faces, in order of preference. The workflow installs fonts-noto-*,
# and the first two URLs are static TTFs that are also fetched when missing.
FONT_FILES = [
    "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoKufiArabic-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]
FONT_URLS = [
    "https://raw.githubusercontent.com/googlefonts/noto-fonts/main/hinted/ttf/NotoNaskhArabic/NotoNaskhArabic-Bold.ttf",
    "https://raw.githubusercontent.com/googlefonts/noto-fonts/main/hinted/ttf/NotoSansArabic/NotoSansArabic-Bold.ttf",
]

CAPTION_SIZE = 84
CAPTION_MAX_WIDTH = 920
CAPTION_MAX_LINES = 3
CAPTION_BOTTOM = 560          # px from the bottom edge (clear of YouTube's UI)
SCENE_GAP = 0.0               # scenes butt up; the narration already pauses


def log(msg: str) -> None:
    print(f"[render] {msg}", flush=True)


def fetch(url: str, dest: Path, timeout: int = 60) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)
    return dest


def pick_font(work: Path) -> Path:
    for path in FONT_FILES:
        if Path(path).exists():
            return Path(path)
    for i, url in enumerate(FONT_URLS):
        try:
            return fetch(url, work / f"font{i}.ttf")
        except Exception as exc:  # noqa: BLE001
            log(f"font download failed ({url}): {exc}")
    raise SystemExit("no Arabic font available")


def shape(text: str) -> str:
    """Visual-order Arabic for builds without Raqm (no-op when Raqm is there)."""
    if HAS_RAQM:
        return text.strip()
    return get_display(arabic_reshaper.reshape(text.strip()))


def line_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont) -> float:
    if HAS_RAQM:
        return draw.textlength(text, font=font, direction="rtl", language="ar")
    return draw.textlength(shape(text), font=font)


def draw_line(draw: ImageDraw.ImageDraw, xy: tuple[float, float], text: str,
              font: ImageFont.FreeTypeFont, fill: tuple[int, int, int, int]) -> None:
    if HAS_RAQM:
        draw.text(xy, text, font=font, fill=fill, anchor="ma",
                  direction="rtl", language="ar")
    else:
        draw.text(xy, shape(text), font=font, fill=fill, anchor="ma")


def wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont) -> list[str]:
    """Greedy word wrap that measures the shaped line, so widths are real."""
    words = text.split()
    lines: list[str] = []
    cur: list[str] = []
    for word in words:
        trial = " ".join(cur + [word])
        if line_width(draw, trial, font) <= CAPTION_MAX_WIDTH or not cur:
            cur.append(word)
        else:
            lines.append(" ".join(cur))
            cur = [word]
    if cur:
        lines.append(" ".join(cur))
    if len(lines) > CAPTION_MAX_LINES:  # keep the tail: it carries the point
        lines = lines[: CAPTION_MAX_LINES - 1] + [" ".join(lines[CAPTION_MAX_LINES - 1 :])]
    return lines


def caption_canvas(size: tuple[int, int], text: str, font: ImageFont.FreeTypeFont) -> Image.Image:
    """A full-frame transparent PNG: soft bottom gradient + a caption block."""
    w, h = size
    canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))

    # Bottom gradient so white text stays readable over bright photos.
    grad = Image.new("L", (1, 620), 0)
    for y in range(620):
        grad.putpixel((0, y), int(200 * (y / 619) ** 1.4))
    grad = grad.resize((w, 620))
    shade = Image.new("RGBA", (w, 620), (0, 0, 0, 255))
    shade.putalpha(grad)
    canvas.alpha_composite(shade, (0, h - 620))

    draw = ImageDraw.Draw(canvas)
    lines = wrap(draw, text, font)
    line_h = int(CAPTION_SIZE * 1.42)
    block_h = line_h * len(lines)
    widths = [line_width(draw, ln, font) for ln in lines]
    box_w = min(w - 60, int(max(widths)) + 90)
    pad_y = 34
    box_h = block_h + pad_y * 2
    x0 = (w - box_w) // 2
    y0 = h - CAPTION_BOTTOM - box_h

    box = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
    ImageDraw.Draw(box).rounded_rectangle(
        [(0, 0), (box_w - 1, box_h - 1)], radius=36, fill=(0, 0, 0, 165)
    )
    box = box.filter(ImageFilter.GaussianBlur(0.6))
    canvas.alpha_composite(box, (x0, y0))

    for i, line in enumerate(lines):
        ty = y0 + pad_y + i * line_h
        draw_line(draw, (w // 2, ty), line, font, (255, 255, 255, 255))

    return canvas


def fallback_background(size: tuple[int, int], seed: int) -> Image.Image:
    """A calm gradient when an image cannot be downloaded."""
    w, h = size
    palettes = [
        ((24, 32, 54), (78, 52, 88)),
        ((18, 40, 46), (34, 74, 70)),
        ((46, 30, 24), (92, 58, 38)),
        ((22, 26, 40), (58, 62, 96)),
    ]
    top, bottom = palettes[seed % len(palettes)]
    img = Image.new("RGB", (w, h), top)
    draw = ImageDraw.Draw(img)
    for y in range(h):
        t = y / (h - 1)
        draw.line(
            [(0, y), (w, y)],
            fill=tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)),
        )
    return img


def prepare_image(src: Path | None, size: tuple[int, int], seed: int) -> Image.Image:
    """Cover-crop to the frame at 1.5x so the zoom has pixels to work with."""
    w, h = size
    big = (int(w * 1.5), int(h * 1.5))
    if src and src.exists():
        try:
            img = Image.open(src).convert("RGB")
            ratio = max(big[0] / img.width, big[1] / img.height)
            img = img.resize((max(1, int(img.width * ratio)), max(1, int(img.height * ratio))), Image.LANCZOS)
            left = (img.width - big[0]) // 2
            top = (img.height - big[1]) // 2
            return img.crop((left, top, left + big[0], top + big[1]))
        except Exception as exc:  # noqa: BLE001
            log(f"image failed ({src.name}): {exc}")
    return fallback_background(big, seed)


def run(cmd: list[str]) -> None:
    log(" ".join(Path(c).name if "/" in c else c for c in cmd[:6]) + (" ..." if len(cmd) > 6 else ""))
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def probe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(out.stdout.strip() or 0.0)


def detect_silences(path: Path) -> list[float]:
    """Midpoints of the pauses in the narration (seconds)."""
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-af",
         "silencedetect=n=-32dB:d=0.22", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    starts = [float(m) for m in re.findall(r"silence_start: ([\d.]+)", out.stderr)]
    ends = [float(m) for m in re.findall(r"silence_end: ([\d.]+)", out.stderr)]
    mids: list[float] = []
    for i, start in enumerate(starts):
        end = ends[i] if i < len(ends) else None
        mids.append((start + end) / 2 if end is not None else start + 0.15)
    return mids


def build_audio(spec: dict, work: Path) -> tuple[Path, float]:
    """Download and normalise the narration to 24 kHz mono PCM."""
    clips = spec.get("audio_clips") or ([spec["audio_url"]] if spec.get("audio_url") else [])
    if not clips:
        raise SystemExit("spec has no audio")
    paths: list[Path] = []
    for i, url in enumerate(clips):
        raw = work / f"clip{i:02d}"
        try:
            fetch(url, raw, timeout=180)
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"audio download failed ({url}): {exc}") from exc
        norm = work / f"clip{i:02d}.wav"
        run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(raw),
             "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(norm)])
        paths.append(norm)

    if len(paths) == 1:
        audio = paths[0]
    else:
        listing = work / "audio.txt"
        listing.write_text("\n".join(f"file '{p}'" for p in paths) + "\n", encoding="utf-8")
        audio = work / "audio.wav"
        run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat",
             "-safe", "0", "-i", str(listing), "-c", "copy", str(audio)])
    return audio, probe_duration(audio)


def scene_lengths(scenes: list[dict], total: float, silences: list[float],
                  snap: float = 1.3) -> list[float]:
    """Split the narration by character weight, then snap each cut to a pause."""
    weights = [max(1, int(s.get("weight") or len(s.get("caption") or s.get("narration") or "x")))
               for s in scenes]
    if len(scenes) == 1:
        return [total]
    share = sum(weights)
    targets: list[float] = []
    acc = 0
    for w in weights[:-1]:
        acc += w
        targets.append(total * acc / share)

    bounds = [0.0]
    for target in targets:
        cut = target
        if silences:
            near = min(silences, key=lambda x: abs(x - target))
            if abs(near - target) <= snap:
                cut = near
        cut = max(cut, bounds[-1] + 1.2)      # never a sub-second flash
        bounds.append(cut)
    bounds.append(max(total, bounds[-1] + 1.0))
    return [round(bounds[i + 1] - bounds[i], 3) for i in range(len(bounds) - 1)]


def render_scene(scene: dict, idx: int, duration: float, work: Path,
                 size: tuple[int, int], fps: int, font: ImageFont.FreeTypeFont) -> Path:
    w, h = size
    frames = max(2, int(round(duration * fps)))

    img_src: Path | None = work / f"src{idx}.img"
    if scene.get("image_url"):
        try:
            fetch(scene["image_url"], img_src, timeout=90)
        except Exception as exc:  # noqa: BLE001
            log(f"image download failed for scene {idx}: {exc}")
            img_src = None
    else:
        img_src = None

    base = prepare_image(img_src, size, idx)
    base_path = work / f"base{idx}.jpg"
    base.save(base_path, quality=92)

    cap_path = work / f"cap{idx}.png"
    caption_canvas(size, scene.get("caption") or "", font).save(cap_path)

    out = work / f"scene{idx}.mp4"
    zoom_end = 1.10 + 0.02 * (idx % 3)
    vf = (
        f"[0:v]zoompan=z='min(1.0+({zoom_end - 1.0:.4f})*on/{frames},1.25)'"
        f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={w}x{h}:fps={fps},"
        f"setsar=1[bg];"
        f"[bg][1:v]overlay=0:0:format=auto,format=yuv420p[v]"
    )
    run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-t", f"{duration:.3f}", "-i", str(base_path),
        "-loop", "1", "-t", f"{duration:.3f}", "-i", str(cap_path),
        "-filter_complex", vf, "-map", "[v]",
        "-r", str(fps), "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-pix_fmt", "yuv420p", str(out),
    ])
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("spec")
    ap.add_argument("--out", default="video.mp4")
    ap.add_argument("--work", default=None)
    args = ap.parse_args()

    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    size = (int(spec.get("width", 1080)), int(spec.get("height", 1920)))
    fps = int(spec.get("fps", 30))
    work = Path(args.work or os.environ.get("RUNNER_TEMP") or "/tmp") / f"job-{spec['job_id']}"
    work.mkdir(parents=True, exist_ok=True)

    font = ImageFont.truetype(str(pick_font(work)), CAPTION_SIZE)
    log(f"job {spec['job_id']}: {len(spec['scenes'])} scenes, {size[0]}x{size[1]}@{fps}")

    audio, total = build_audio(spec, work)
    silences = detect_silences(audio)
    lengths = scene_lengths(spec["scenes"], total, silences)
    log(f"narration {total:.2f}s, {len(silences)} pauses, scenes: "
        + ", ".join(f"{d:.2f}s" for d in lengths))

    parts = [
        render_scene(scene, i, lengths[i], work, size, fps, font)
        for i, scene in enumerate(spec["scenes"])
    ]

    listing = work / "concat.txt"
    listing.write_text("".join(f"file '{p}'\n" for p in parts), encoding="utf-8")
    silent = work / "silent.mp4"
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat",
         "-safe", "0", "-i", str(listing), "-c", "copy", str(silent)])

    out = Path(args.out)
    run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(silent), "-i", str(audio),
        "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
        "-shortest", "-movflags", "+faststart", str(out),
    ])

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration,size",
         "-of", "json", str(out)],
        capture_output=True, text=True, check=True,
    )
    info = json.loads(probe.stdout)["format"]
    log(f"done: {out} {info.get('duration')}s {info.get('size')} bytes")
    print(json.dumps({"video": str(out), "duration": info.get("duration"),
                      "bytes": info.get("size")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
