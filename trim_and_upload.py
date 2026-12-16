#!/usr/bin/env python3
"""
Split a long video into fixed-interval clips (e.g. 2h -> 240 x 30s parts)
and upload them to YouTube as Shorts (Reels).
"""

from __future__ import annotations

import argparse
import datetime as dt
import functools
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path
from typing import Any

YOUTUBE_UPLOAD_SCOPE = ["https://www.googleapis.com/auth/youtube.upload"]
RETRIABLE_STATUS_CODES = {500, 502, 503, 504}
MAX_UPLOAD_RETRIES = 6


def configure_stdio() -> None:
    """Force UTF-8 stdout/stderr so filenames/titles with emojis never fail on Windows charmap."""
    for stream in (sys.stdout, sys.stderr):
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        enc = (getattr(stream, "encoding", None) or "").lower().replace("_", "-")
        if enc != "utf-8":
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def probe_duration(video_path: Path) -> float:
    """Return video duration in seconds using ffprobe."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError(
            f"ffprobe failed on '{video_path}': {result.stderr.strip()}"
        )
    return float(result.stdout.strip())


@functools.lru_cache(maxsize=1)
def find_default_font() -> Path | None:
    """Locate a bold sans-serif system font across Windows, Linux, and macOS."""
    candidates = [
        # Windows
        Path("C:/Windows/Fonts/arialbd.ttf"),
        Path("C:/Windows/Fonts/segoeuib.ttf"),
        Path("C:/Windows/Fonts/calibrib.ttf"),
        Path("C:/Windows/Fonts/arial.ttf"),
        # Linux
        Path("/usr/share/fonts/liberation/LiberationSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
        Path("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/noto/NotoSans-Bold.ttf"),
        Path("/usr/share/fonts/TTF/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        # macOS
        Path("/Library/Fonts/Arial Bold.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
        Path("/System/Library/Fonts/Helvetica.ttc"),
    ]
    for path in candidates:
        if path.is_file():
            return path

    # Linux fontconfig fallback
    try:
        res = subprocess.run(
            ["fc-match", "-f", "%{file}", "sans-serif:bold"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
        )
        if res.returncode == 0 and res.stdout.strip():
            p = Path(res.stdout.strip())
            if p.is_file():
                return p
    except Exception:
        pass
    return None


@functools.lru_cache(maxsize=1)
def supports_drawtext_align() -> bool:
    """Return True if the installed ffmpeg build supports drawtext text_align."""
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-h", "filter=drawtext"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        return "text_align" in res.stdout
    except Exception:
        return False


def escape_ffmpeg_path(path: Path) -> str:
    """Escape a filesystem path for use inside an ffmpeg filter option value."""
    s = path.resolve().as_posix()
    s = s.replace("\\", "/")
    s = s.replace(":", r"\:")
    s = s.replace("'", r"\'")
    return s


def wrap_overlay_text(text: str, font_size: int, canvas_width: int = 1080) -> str:
    """Wrap overlay text to fit safely within canvas_width while preserving explicit newlines."""
    # Interpret literal "\n" sequences from CLI/UI inputs as real line breaks
    normalized = text.replace("\\n", "\n")
    usable_px = max(300, int(canvas_width * 0.84))
    max_chars = max(12, int(usable_px / max(12, font_size * 0.58)))
    wrapped_lines: list[str] = []
    for raw_line in normalized.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            wrapped_lines.append("")
        else:
            wrapped_lines.extend(
                textwrap.wrap(
                    stripped,
                    width=max_chars,
                    break_long_words=True,
                    break_on_hyphens=True,
                )
            )
    return "\n".join(wrapped_lines)


def build_drawtext_filter(
    text_file: Path,
    position: str,
    font_size: int,
    font_color: str,
    box_bg: str,
    font_path: Path | None,
) -> str:
    """Construct a cross-platform ffmpeg drawtext filter using textfile= for safe UTF-8 text."""
    y_map = {
        "top": "h*0.11",
        "center": "(h-text_h)/2",
        "bottom": "h*0.76-text_h/2",
    }
    y_expr = y_map.get(position, y_map["top"])

    opts = [
        f"textfile='{escape_ffmpeg_path(text_file)}'",
        "expansion=none",
        f"fontsize={font_size}",
        f"fontcolor={font_color}",
        "x=(w-text_w)/2",
        f"y={y_expr}",
        "line_spacing=12",
        "borderw=3",
        "bordercolor=black@0.85",
    ]

    resolved_font = font_path if (font_path and font_path.is_file()) else find_default_font()
    if resolved_font is not None:
        opts.insert(0, f"fontfile='{escape_ffmpeg_path(resolved_font)}'")

    if supports_drawtext_align():
        opts.append("text_align=C")

    if box_bg and box_bg.lower() != "none":
        opts.extend(["box=1", f"boxcolor={box_bg}", "boxborderw=22"])

    return "drawtext=" + ":".join(opts)


def build_ffmpeg_cmd(
    input_path: Path,
    output_path: Path,
    start_sec: float,
    duration_sec: float,
    aspect: str,
    fast_copy: bool,
    preset: str,
    crf: int,
    drawtext_filter: str | None = None,
) -> list[str]:
    """Build ffmpeg command for trimming (and optionally converting to 9:16 Shorts + text overlay)."""
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{start_sec:.3f}",
        "-i",
        str(input_path),
        "-t",
        f"{duration_sec:.3f}",
    ]

    if aspect == "original" and fast_copy and not drawtext_filter:
        cmd.extend(
            [
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-c",
                "copy",
                "-avoid_negative_ts",
                "make_zero",
                "-movflags",
                "+faststart",
                str(output_path),
            ]
        )
        return cmd

    if aspect == "blur":
        tail = f",setsar=1,{drawtext_filter}[outv]" if drawtext_filter else ",setsar=1[outv]"
        filter_complex = (
            "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,boxblur=20:5[bg];"
            "[0:v]scale=1080:1920:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2{tail}"
        )
        cmd.extend(["-filter_complex", filter_complex, "-map", "[outv]", "-map", "0:a:0?"])
    elif aspect == "crop":
        vf = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1"
        if drawtext_filter:
            vf = f"{vf},{drawtext_filter}"
        cmd.extend(["-vf", vf, "-map", "0:v:0", "-map", "0:a:0?"])
    else:
        if drawtext_filter:
            cmd.extend(["-vf", drawtext_filter])
        cmd.extend(["-map", "0:v:0", "-map", "0:a:0?"])

    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            str(crf),
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
    )
    return cmd


def trim_video(
    input_path: Path,
    output_dir: Path,
    interval: float,
    min_duration: float,
    aspect: str,
    fast_copy: bool,
    preset: str,
    crf: int,
    start_part: int,
    end_part: int | None,
    overwrite: bool,
    base_name: str = "",
    title_template: str = "{name} - Part {part}/{total} #Shorts",
    overlay_text: str | None = None,
    overlay_position: str = "top",
    overlay_size: int = 52,
    overlay_color: str = "white",
    overlay_bg: str = "black@0.55",
    overlay_font: Path | None = None,
) -> tuple[list[tuple[int, Path]], int]:
    """Split video into fixed-interval segments. Returns (list of (part_num, path), total_parts)."""
    configure_stdio()
    duration = probe_duration(input_path)
    raw_parts = math.ceil(duration / interval)

    # Check whether the trailing partial clip meets min_duration
    segments: list[tuple[int, float, float]] = []
    for idx in range(raw_parts):
        part_num = idx + 1
        seg_start = idx * interval
        seg_len = min(interval, duration - seg_start)
        if seg_len < min_duration and part_num > 1:
            print(
                f"[trim] Skipping trailing part {part_num} ({seg_len:.2f}s < min {min_duration}s)"
            )
            continue
        segments.append((part_num, seg_start, seg_len))

    total_parts = len(segments)
    width = max(3, len(str(total_parts)))
    output_dir.mkdir(parents=True, exist_ok=True)
    effective_name = base_name or input_path.stem

    if overlay_text and aspect == "original" and fast_copy:
        print("[trim] Note: Text overlay requires re-encoding; disabling --fast-copy.")
        fast_copy = False

    print(
        f"[trim] Input: {input_path.name} | Duration: {duration:.2f}s | "
        f"Interval: {interval}s | Total parts: {total_parts} | Aspect: {aspect}"
        + (f" | Overlay: {overlay_position}" if overlay_text else "")
    )

    produced: list[tuple[int, Path]] = []
    for part_num, seg_start, seg_len in segments:
        if part_num < start_part:
            continue
        if end_part is not None and part_num > end_part:
            break

        out_file = output_dir / f"part_{part_num:0{width}d}.mp4"
        if out_file.exists() and out_file.stat().st_size > 0 and not overwrite:
            print(f"[trim] Part {part_num}/{total_parts} already exists -> {out_file.name} (skip)")
            produced.append((part_num, out_file))
            continue

        print(
            f"[trim] Creating part {part_num}/{total_parts} "
            f"({seg_start:.1f}s -> {seg_start + seg_len:.1f}s) -> {out_file.name}"
        )

        tmp_text_file: Path | None = None
        drawtext_filter: str | None = None
        try:
            if overlay_text:
                clean_title = re.sub(
                    r"\s*#shorts\b",
                    "",
                    title_template.format(
                        name=effective_name, part=part_num, total=total_parts
                    ),
                    flags=re.IGNORECASE,
                ).strip()
                rendered = overlay_text.format(
                    name=effective_name,
                    part=part_num,
                    total=total_parts,
                    title=clean_title,
                )
                wrapped = wrap_overlay_text(rendered, font_size=overlay_size)
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    suffix=".txt",
                    prefix="vt_overlay_",
                    delete=False,
                ) as tf:
                    tf.write(wrapped)
                    tmp_text_file = Path(tf.name)

                drawtext_filter = build_drawtext_filter(
                    text_file=tmp_text_file,
                    position=overlay_position,
                    font_size=overlay_size,
                    font_color=overlay_color,
                    box_bg=overlay_bg,
                    font_path=overlay_font,
                )

            cmd = build_ffmpeg_cmd(
                input_path=input_path,
                output_path=out_file,
                start_sec=seg_start,
                duration_sec=seg_len,
                aspect=aspect,
                fast_copy=fast_copy,
                preset=preset,
                crf=crf,
                drawtext_filter=drawtext_filter,
            )
            res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if res.returncode != 0:
                raise RuntimeError(
                    f"ffmpeg failed on part {part_num}: {res.stderr.strip()}"
                )
        finally:
            if tmp_text_file and tmp_text_file.exists():
                tmp_text_file.unlink(missing_ok=True)

        produced.append((part_num, out_file))

    return produced, total_parts


def load_existing_parts(
    output_dir: Path, start_part: int, end_part: int | None
) -> tuple[list[tuple[int, Path]], int]:
    """Load already-trimmed part_*.mp4 clips from output_dir."""
    files = sorted(output_dir.glob("part_*.mp4"))
    if not files:
        raise FileNotFoundError(f"No part_*.mp4 files found in {output_dir}")

    all_parts: list[tuple[int, Path]] = []
    for f in files:
        stem_num = f.stem.replace("part_", "")
        try:
            num = int(stem_num)
        except ValueError:
            continue
        all_parts.append((num, f))

    all_parts.sort(key=lambda x: x[0])
    total_parts = all_parts[-1][0]
    filtered = [
        (num, p)
        for num, p in all_parts
        if num >= start_part and (end_part is None or num <= end_part)
    ]
    return filtered, total_parts


def get_youtube_service(client_secrets: Path, token_path: Path):
    """Authenticate via OAuth 2.0 and return a YouTube Data API v3 client."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(
            str(token_path), YOUTUBE_UPLOAD_SCOPE
        )

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not client_secrets.exists():
                raise FileNotFoundError(
                    f"Missing OAuth client secrets file: {client_secrets}\n"
                    "Download your Desktop App OAuth JSON from Google Cloud Console "
                    "(APIs & Services -> Credentials) and save it there."
                )
            flow = InstalledAppFlow.from_client_secrets_file(
                str(client_secrets), YOUTUBE_UPLOAD_SCOPE
            )
            creds = flow.run_local_server(port=0)
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json(), encoding="utf-8")

    return build("youtube", "v3", credentials=creds)


def format_title(template: str, name: str, part: int, total: int) -> str:
    """Format YouTube title and enforce YouTube's 100-character limit."""
    title = template.format(name=name, part=part, total=total).strip()
    if len(title) <= 100:
        return title
    suffix = " #Shorts" if "#Shorts" in title and not title[:100].endswith("#Shorts") else ""
    max_len = 100 - len(suffix)
    return title[: max_len - 1].rstrip() + "…" + suffix


def load_state(state_path: Path) -> dict[str, Any]:
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {"uploaded": {}}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def upload_single_video(
    youtube: Any,
    video_path: Path,
    title: str,
    description: str,
    tags: list[str],
    category_id: str,
    privacy: str,
    made_for_kids: bool,
    publish_at: str | None = None,
) -> str:
    """Upload a single video with resumable upload & exponential backoff. Returns video ID."""
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    status_body: dict[str, Any] = {
        "privacyStatus": "private" if publish_at else privacy,
        "selfDeclaredMadeForKids": made_for_kids,
    }
    if publish_at:
        status_body["publishAt"] = publish_at

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": category_id,
        },
        "status": status_body,
    }

    media = MediaFileUpload(
        str(video_path),
        mimetype="video/mp4",
        chunksize=4 * 1024 * 1024,
        resumable=True,
    )
    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
    )

    response = None
    retry = 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                pct = int(status.progress() * 100)
                print(f"  [upload] {video_path.name}: {pct}%", end="\r", flush=True)
        except HttpError as e:
            err_content = e.content.decode("utf-8", errors="ignore") if e.content else str(e)
            if e.resp.status in (403, 429) and (
                "quotaExceeded" in err_content or "uploadLimitExceeded" in err_content
            ):
                raise QuotaExceededError(err_content) from e
            if e.resp.status in RETRIABLE_STATUS_CODES:
                retry += 1
                if retry > MAX_UPLOAD_RETRIES:
                    raise
                sleep_s = random.uniform(1, 2**retry)
                print(
                    f"\n  [upload] Retriable HTTP {e.resp.status}, retrying in {sleep_s:.1f}s..."
                )
                time.sleep(sleep_s)
            else:
                raise
        except Exception:
            retry += 1
            if retry > MAX_UPLOAD_RETRIES:
                raise
            sleep_s = random.uniform(1, 2**retry)
            print(f"\n  [upload] Transient error, retrying in {sleep_s:.1f}s...")
            time.sleep(sleep_s)

    print(" " * 60, end="\r")
    return response["id"]


class QuotaExceededError(RuntimeError):
    """Raised when YouTube Data API daily quota or upload limit is reached."""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Trim a video into fixed intervals and upload each clip as a YouTube Short."
    )
    parser.add_argument("-i", "--input", type=Path, help="Path to source video file")
    parser.add_argument(
        "-t",
        "--interval",
        type=float,
        default=30.0,
        help="Clip duration in seconds (default: 30)",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=None,
        help="Output folder for trimmed clips (default: ./output/<video_stem>)",
    )
    parser.add_argument(
        "--aspect",
        choices=["blur", "crop", "original"],
        default="blur",
        help=(
            "Output aspect ratio for YouTube Shorts: "
            "'blur' (9:16 with blurred background, default), "
            "'crop' (9:16 center crop), "
            "'original' (keep original framing)"
        ),
    )
    parser.add_argument(
        "--fast-copy",
        action="store_true",
        help="With --aspect original, use stream copy (-c copy) for instant splitting (keyframe-aligned)",
    )
    parser.add_argument(
        "--preset",
        default="veryfast",
        help="ffmpeg x264 encoding preset (default: veryfast)",
    )
    parser.add_argument(
        "--crf",
        type=int,
        default=23,
        help="ffmpeg x264 quality CRF, lower is better (default: 23)",
    )
    parser.add_argument(
        "--min-duration",
        type=float,
        default=3.0,
        help="Skip trailing partial clip shorter than this many seconds (default: 3)",
    )
    parser.add_argument(
        "--start-part",
        type=int,
        default=1,
        help="1-indexed first part to process (default: 1)",
    )
    parser.add_argument(
        "--end-part",
        type=int,
        default=None,
        help="1-indexed last part to process (default: all)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Re-trim clips even if part_XXX.mp4 already exists",
    )

    # Text overlay options
    parser.add_argument(
        "--overlay-text",
        default=None,
        help=(
            'Burn text onto the video. Supports {name}, {part}, {total}, {title}, and \\n '
            '(e.g. "{name}\\nPart {part}/{total}" or "{title}")'
        ),
    )
    parser.add_argument(
        "--overlay-position",
        choices=["top", "center", "bottom"],
        default="top",
        help="Vertical placement for text overlay (default: top)",
    )
    parser.add_argument(
        "--overlay-size",
        type=int,
        default=52,
        help="Font size in pixels for text overlay (default: 52)",
    )
    parser.add_argument(
        "--overlay-color",
        default="white",
        help="Text color (name or #RRGGBB, default: white)",
    )
    parser.add_argument(
        "--overlay-bg",
        default="black@0.55",
        help='Background box color (e.g. "black@0.55", "red@0.75", or "none", default: black@0.55)',
    )
    parser.add_argument(
        "--overlay-font",
        type=Path,
        default=None,
        help="Optional path to a .ttf/.otf font file (auto-detects system bold sans-serif if omitted)",
    )

    # Mode switches
    parser.add_argument(
        "--trim-only",
        action="store_true",
        help="Only trim the video into clips; do not upload to YouTube",
    )
    parser.add_argument(
        "--upload-only",
        action="store_true",
        help="Skip trimming and upload existing part_*.mp4 clips from --output-dir",
    )

    # YouTube metadata & upload controls
    parser.add_argument(
        "--name",
        default=None,
        help="Base video name used in {name} template (defaults to input filename stem)",
    )
    parser.add_argument(
        "--title-template",
        default="{name} - Part {part}/{total} #Shorts",
        help='Title template using {name}, {part}, {total} (default: "{name} - Part {part}/{total} #Shorts")',
    )
    parser.add_argument(
        "--description",
        default="Part {part} of {total} #Shorts",
        help='Description template using {name}, {part}, {total} (default: "Part {part} of {total} #Shorts")',
    )
    parser.add_argument(
        "--tags",
        default="shorts,reels",
        help="Comma-separated YouTube tags (default: shorts,reels)",
    )
    parser.add_argument(
        "--category",
        default="22",
        help="YouTube video category ID (default: 22 = People & Blogs)",
    )
    parser.add_argument(
        "--privacy",
        choices=["private", "unlisted", "public"],
        default="private",
        help="Video privacy status (default: private)",
    )
    parser.add_argument(
        "--made-for-kids",
        action="store_true",
        help="Mark uploaded videos as made for kids",
    )
    parser.add_argument(
        "--schedule-start",
        default=None,
        help="ISO-8601 UTC start time to schedule publishing, e.g. 2026-12-20T12:00:00Z (forces privacy=private until published)",
    )
    parser.add_argument(
        "--schedule-interval-min",
        type=int,
        default=60,
        help="Minutes between scheduled publishes when --schedule-start is set (default: 60)",
    )
    parser.add_argument(
        "--max-uploads",
        type=int,
        default=None,
        help="Stop after uploading N clips in this run (helpful for YouTube's default 6 uploads/day quota)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=5.0,
        help="Seconds to wait between uploads (default: 5)",
    )
    parser.add_argument(
        "--delete-after-upload",
        action="store_true",
        help="Delete local clip file after it is successfully uploaded",
    )
    parser.add_argument(
        "--client-secrets",
        type=Path,
        default=Path("client_secrets.json"),
        help="Path to Google OAuth client_secrets.json (default: ./client_secrets.json)",
    )
    parser.add_argument(
        "--token",
        type=Path,
        default=Path("token.json"),
        help="Path to store cached OAuth token.json (default: ./token.json)",
    )
    return parser.parse_args()


def main() -> int:
    configure_stdio()
    args = parse_args()

    if args.interval <= 0:
        print("Error: --interval must be > 0", file=sys.stderr)
        return 1

    if not args.upload_only and not args.input:
        print("Error: --input is required unless --upload-only is specified", file=sys.stderr)
        return 1

    if args.upload_only and not args.output_dir:
        print("Error: --output-dir is required with --upload-only", file=sys.stderr)
        return 1

    if args.input and not args.input.exists():
        print(f"Error: Input file not found: {args.input}", file=sys.stderr)
        return 1

    base_name = args.name or (args.input.stem if args.input else args.output_dir.name)
    output_dir = args.output_dir or (Path("output") / base_name)

    # Step 1: Trim (or discover existing clips)
    if args.upload_only:
        parts, total_parts = load_existing_parts(output_dir, args.start_part, args.end_part)
        print(f"[upload-only] Found {len(parts)} clip(s) in {output_dir} (total parts: {total_parts})")
    else:
        parts, total_parts = trim_video(
            input_path=args.input,
            output_dir=output_dir,
            interval=args.interval,
            min_duration=args.min_duration,
            aspect=args.aspect,
            fast_copy=args.fast_copy,
            preset=args.preset,
            crf=args.crf,
            start_part=args.start_part,
            end_part=args.end_part,
            overwrite=args.overwrite,
            base_name=base_name,
            title_template=args.title_template,
            overlay_text=args.overlay_text,
            overlay_position=args.overlay_position,
            overlay_size=args.overlay_size,
            overlay_color=args.overlay_color,
            overlay_bg=args.overlay_bg,
            overlay_font=args.overlay_font,
        )

    if args.trim_only:
        print(f"[done] Trimmed {len(parts)} clip(s) into {output_dir}")
        return 0

    # Step 2: Upload to YouTube Shorts
    state_path = output_dir / "upload_state.json"
    state = load_state(state_path)
    uploaded_map: dict[str, Any] = state.setdefault("uploaded", {})

    schedule_dt: dt.datetime | None = None
    if args.schedule_start:
        schedule_dt = dt.datetime.fromisoformat(args.schedule_start.replace("Z", "+00:00"))
        if schedule_dt.tzinfo is None:
            schedule_dt = schedule_dt.replace(tzinfo=dt.timezone.utc)

    tags = [t.strip() for t in args.tags.split(",") if t.strip()]
    youtube = get_youtube_service(args.client_secrets, args.token)

    uploaded_this_run = 0
    for part_num, clip_path in parts:
        key = str(part_num)
        if key in uploaded_map:
            print(
                f"[upload] Part {part_num}/{total_parts} already uploaded "
                f"(https://youtube.com/shorts/{uploaded_map[key]['video_id']}) -> skip"
            )
            continue

        if args.max_uploads is not None and uploaded_this_run >= args.max_uploads:
            print(
                f"[upload] Reached --max-uploads={args.max_uploads}. "
                "Re-run the same command later to resume from the next part."
            )
            break

        title = format_title(args.title_template, base_name, part_num, total_parts)
        description = args.description.format(
            name=base_name, part=part_num, total=total_parts
        )

        publish_at_iso: str | None = None
        if schedule_dt is not None:
            slot_dt = schedule_dt + dt.timedelta(
                minutes=args.schedule_interval_min * (part_num - args.start_part)
            )
            publish_at_iso = slot_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        print(f"[upload] Uploading part {part_num}/{total_parts}: '{title}' ({clip_path.name})")
        try:
            video_id = upload_single_video(
                youtube=youtube,
                video_path=clip_path,
                title=title,
                description=description,
                tags=tags,
                category_id=args.category,
                privacy=args.privacy,
                made_for_kids=args.made_for_kids,
                publish_at=publish_at_iso,
            )
        except QuotaExceededError as exc:
            print(
                f"\n[quota] YouTube API quota/upload limit reached at part {part_num}/{total_parts}.\n"
                f"Details: {exc}\n"
                f"Progress saved in {state_path}. Re-run tomorrow (or after quota reset) to resume automatically.",
                file=sys.stderr,
            )
            return 2

        url = f"https://youtube.com/shorts/{video_id}"
        print(f"[upload] Uploaded part {part_num}/{total_parts} -> {url}")

        uploaded_map[key] = {
            "video_id": video_id,
            "url": url,
            "file": clip_path.name,
            "title": title,
            "uploaded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "publish_at": publish_at_iso,
        }
        save_state(state_path, state)
        uploaded_this_run += 1

        if args.delete_after_upload and clip_path.exists():
            clip_path.unlink()

        if args.delay > 0 and uploaded_this_run < len(parts):
            time.sleep(args.delay)

    print(
        f"[done] Uploaded {uploaded_this_run} video(s) this run "
        f"({len(uploaded_map)}/{total_parts} total tracked in {state_path})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
