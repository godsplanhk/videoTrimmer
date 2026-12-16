#!/usr/bin/env python3
"""
Lightweight local Web UI for videoTrimmer (stdlib only, cross-platform).
Serves a modern single-page dashboard at http://127.0.0.1:8765 and spawns
trim_and_upload.py with live SSE log streaming, progress tracking,
file browsing, and clip preview.
"""

from __future__ import annotations

import argparse
import json
import math
import mimetypes
import os
import queue
import re
import string
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
TRIM_SCRIPT = SCRIPT_DIR / "trim_and_upload.py"
STATIC_INDEX = SCRIPT_DIR / "ui_static" / "index.html"
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".flv", ".ts", ".wmv"}

TRIM_RE = re.compile(r"\[trim\]\s+(?:Creating|Part)\s+(?:part\s+)?(\d+)/(\d+)", re.IGNORECASE)
UPLOAD_RE = re.compile(r"\[upload\]\s+(?:Uploading|Uploaded|Part)\s+(?:part\s+)?(\d+)/(\d+)", re.IGNORECASE)


class JobManager:
    """Manages a single background trim_and_upload.py run and broadcasts logs to SSE clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.process: subprocess.Popen[str] | None = None
        self.running: bool = False
        self.phase: str = "idle"  # idle | running | done | error | stopped | quota
        self.stage: str = ""  # trim | upload
        self.current: int = 0
        self.total: int = 0
        self.exit_code: int | None = None
        self.output_dir: str = ""
        self.logs: list[str] = []
        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "phase": self.phase,
                "stage": self.stage,
                "current": self.current,
                "total": self.total,
                "exit_code": self.exit_code,
                "output_dir": self.output_dir,
                "logs": self.logs[-400:],
            }

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=500)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _broadcast(self, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass

    def _append_log(self, line: str) -> None:
        with self._lock:
            self.logs.append(line)
            if len(self.logs) > 2000:
                self.logs = self.logs[-1000:]

            m_trim = TRIM_RE.search(line)
            if m_trim:
                self.stage = "trim"
                self.current = int(m_trim.group(1))
                self.total = int(m_trim.group(2))
            m_up = UPLOAD_RE.search(line)
            if m_up:
                self.stage = "upload"
                self.current = int(m_up.group(1))
                self.total = int(m_up.group(2))

            progress_evt = {
                "type": "progress",
                "stage": self.stage,
                "current": self.current,
                "total": self.total,
                "phase": self.phase,
                "running": self.running,
            }

        self._broadcast({"type": "log", "line": line})
        self._broadcast(progress_evt)

    def start(self, payload: dict[str, Any]) -> tuple[bool, str]:
        with self._lock:
            if self.running:
                return False, "A job is already running."

        cmd, resolved_out_dir, err = build_cli_command(payload)
        if err:
            return False, err

        with self._lock:
            self.running = True
            self.phase = "running"
            self.stage = "upload" if payload.get("mode") == "upload_only" else "trim"
            self.current = 0
            self.total = 0
            self.exit_code = None
            self.output_dir = str(resolved_out_dir)
            self.logs = []

        self._broadcast(
            {
                "type": "state",
                "running": True,
                "phase": "running",
                "stage": self.stage,
                "current": 0,
                "total": 0,
                "output_dir": str(resolved_out_dir),
            }
        )
        self._append_log(f"$ {' '.join(cmd)}")

        thread = threading.Thread(target=self._run_worker, args=(cmd,), daemon=True)
        thread.start()
        return True, "Started"

    def _run_worker(self, cmd: list[str]) -> None:
        try:
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8:replace"
            proc = subprocess.Popen(
                cmd,
                cwd=str(SCRIPT_DIR),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            with self._lock:
                self.process = proc

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                if line.strip():
                    self._append_log(line)

            rc = proc.wait()
            with self._lock:
                was_stopped = self.phase == "stopped"
                self.process = None
                self.running = False
                self.exit_code = rc
                if was_stopped:
                    final_phase = "stopped"
                elif rc == 0:
                    final_phase = "done"
                elif rc == 2:
                    final_phase = "quota"
                else:
                    final_phase = "error"
                self.phase = final_phase
        except Exception as exc:
            self._append_log(f"[error] Failed to launch worker: {exc}")
            with self._lock:
                self.process = None
                self.running = False
                self.exit_code = -1
                self.phase = "error"

        snap = self.snapshot()
        self._broadcast(
            {
                "type": "state",
                "running": snap["running"],
                "phase": snap["phase"],
                "stage": snap["stage"],
                "current": snap["current"],
                "total": snap["total"],
                "exit_code": snap["exit_code"],
                "output_dir": snap["output_dir"],
            }
        )

    def stop(self) -> tuple[bool, str]:
        with self._lock:
            if not self.running or self.process is None:
                return False, "No running job."
            self.phase = "stopped"
            proc = self.process
        try:
            proc.terminate()
            self._append_log("[ui] Termination requested by user...")
            return True, "Stopping job..."
        except Exception as exc:
            return False, str(exc)


JOB_MANAGER = JobManager()


def build_cli_command(payload: dict[str, Any]) -> tuple[list[str], Path, str | None]:
    mode = payload.get("mode", "trim_only")  # trim_only | trim_and_upload | upload_only
    input_path_str = (payload.get("input") or "").strip()
    output_dir_str = (payload.get("output_dir") or "").strip()

    if mode != "upload_only":
        if not input_path_str:
            return [], Path(), "Please select an input video file."
        in_path = Path(input_path_str).expanduser()
        if not in_path.is_file():
            return [], Path(), f"Input file not found: {in_path}"
    else:
        in_path = None
        if not output_dir_str:
            return [], Path(), "Please select an output folder for Upload Only mode."

    base_name = (payload.get("name") or "").strip()
    if not base_name:
        base_name = in_path.stem if in_path else Path(output_dir_str).name

    resolved_out_dir = (
        Path(output_dir_str).expanduser()
        if output_dir_str
        else (SCRIPT_DIR / "output" / base_name)
    )

    cmd = [sys.executable, "-u", str(TRIM_SCRIPT)]

    if mode == "trim_only":
        cmd.append("--trim-only")
    elif mode == "upload_only":
        cmd.append("--upload-only")

    if in_path is not None:
        cmd.extend(["-i", str(in_path)])

    cmd.extend(["-o", str(resolved_out_dir)])

    interval = payload.get("interval", 30)
    try:
        interval_val = float(interval)
        if interval_val <= 0:
            return [], resolved_out_dir, "Interval must be greater than 0."
    except (TypeError, ValueError):
        return [], resolved_out_dir, "Invalid interval value."
    cmd.extend(["-t", str(interval_val)])

    aspect = payload.get("aspect", "blur")
    if aspect in ("blur", "crop", "original"):
        cmd.extend(["--aspect", aspect])
    if aspect == "original" and payload.get("fast_copy"):
        cmd.append("--fast-copy")

    if payload.get("preset"):
        cmd.extend(["--preset", str(payload["preset"])])
    if payload.get("crf") not in (None, ""):
        cmd.extend(["--crf", str(int(payload["crf"]))])
    if payload.get("min_duration") not in (None, ""):
        cmd.extend(["--min-duration", str(float(payload["min_duration"]))])
    if payload.get("start_part") not in (None, ""):
        cmd.extend(["--start-part", str(int(payload["start_part"]))])
    if payload.get("end_part") not in (None, ""):
        cmd.extend(["--end-part", str(int(payload["end_part"]))])
    if payload.get("overwrite"):
        cmd.append("--overwrite")

    cmd.extend(["--name", base_name])
    if payload.get("title_template"):
        cmd.extend(["--title-template", str(payload["title_template"])])

    # Text overlay options
    overlay_text = (payload.get("overlay_text") or "").strip()
    if overlay_text:
        cmd.extend(["--overlay-text", overlay_text])
        overlay_pos = payload.get("overlay_position", "top")
        if overlay_pos in ("top", "center", "bottom"):
            cmd.extend(["--overlay-position", overlay_pos])
        if payload.get("overlay_size") not in (None, ""):
            cmd.extend(["--overlay-size", str(int(payload["overlay_size"]))])
        if payload.get("overlay_color"):
            cmd.extend(["--overlay-color", str(payload["overlay_color"]).strip()])
        if payload.get("overlay_bg"):
            cmd.extend(["--overlay-bg", str(payload["overlay_bg"]).strip()])

    # Upload options
    if mode != "trim_only":
        if payload.get("description") is not None:
            cmd.extend(["--description", str(payload["description"])])
        if payload.get("tags") is not None:
            cmd.extend(["--tags", str(payload["tags"])])
        if payload.get("privacy") in ("private", "unlisted", "public"):
            cmd.extend(["--privacy", str(payload["privacy"])])
        if payload.get("category"):
            cmd.extend(["--category", str(payload["category"])])
        if payload.get("made_for_kids"):
            cmd.append("--made-for-kids")
        if payload.get("max_uploads") not in (None, ""):
            cmd.extend(["--max-uploads", str(int(payload["max_uploads"]))])
        if payload.get("delay") not in (None, ""):
            cmd.extend(["--delay", str(float(payload["delay"]))])
        if payload.get("schedule_start"):
            cmd.extend(["--schedule-start", str(payload["schedule_start"]).strip()])
            if payload.get("schedule_interval_min") not in (None, ""):
                cmd.extend(["--schedule-interval-min", str(int(payload["schedule_interval_min"]))])
        if payload.get("delete_after_upload"):
            cmd.append("--delete-after-upload")

    return cmd, resolved_out_dir, None


def probe_video_info(path_str: str) -> dict[str, Any]:
    path = Path(path_str).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")

    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration,size:stream=width,height,codec_type",
        "-of",
        "json",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "ffprobe failed")

    data = json.loads(res.stdout)
    fmt = data.get("format", {})
    duration = float(fmt.get("duration", 0.0))
    size_bytes = int(fmt.get("size", path.stat().st_size))
    width = 0
    height = 0
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            width = int(stream.get("width", 0))
            height = int(stream.get("height", 0))
            break

    return {
        "path": str(path),
        "name": path.name,
        "stem": path.stem,
        "duration": duration,
        "size_bytes": size_bytes,
        "width": width,
        "height": height,
        "default_output_dir": str(SCRIPT_DIR / "output" / path.stem),
    }


def list_filesystem(path_str: str, only_dirs: bool = False) -> dict[str, Any]:
    if not path_str:
        target = Path.home()
    else:
        target = Path(path_str).expanduser()
        if not target.exists():
            target = Path.home()
        elif target.is_file():
            target = target.parent

    entries: list[dict[str, Any]] = []
    try:
        items = sorted(
            target.iterdir(),
            key=lambda p: (not p.is_dir(), p.name.lower()),
        )
    except PermissionError:
        items = []

    for item in items:
        if item.name.startswith(".") and item.name != ".venv":
            continue
        try:
            is_dir = item.is_dir()
        except OSError:
            continue

        if is_dir:
            entries.append({"name": item.name, "path": str(item), "is_dir": True})
        elif not only_dirs:
            ext = item.suffix.lower()
            if ext in VIDEO_EXTENSIONS or ext == ".json":
                try:
                    size = item.stat().st_size
                except OSError:
                    size = 0
                entries.append(
                    {
                        "name": item.name,
                        "path": str(item),
                        "is_dir": False,
                        "size_bytes": size,
                        "is_video": ext in VIDEO_EXTENSIONS,
                    }
                )

    roots: list[str] = []
    if os.name == "nt":
        for letter in string.ascii_uppercase:
            drive = f"{letter}:\\"
            if os.path.exists(drive):
                roots.append(drive)
    else:
        roots = [str(Path.home()), str(SCRIPT_DIR), "/"]

    parent = str(target.parent) if target.parent != target else None
    return {
        "current": str(target),
        "parent": parent,
        "roots": roots,
        "entries": entries,
    }


def list_clips(output_dir_str: str) -> dict[str, Any]:
    if not output_dir_str:
        return {"output_dir": "", "clips": []}
    out_dir = Path(output_dir_str).expanduser()
    if not out_dir.is_dir():
        return {"output_dir": str(out_dir), "clips": []}

    state_file = out_dir / "upload_state.json"
    uploaded: dict[str, Any] = {}
    if state_file.is_file():
        try:
            uploaded = json.loads(state_file.read_text(encoding="utf-8")).get("uploaded", {})
        except Exception:
            uploaded = {}

    clips: list[dict[str, Any]] = []
    for f in sorted(out_dir.glob("part_*.mp4")):
        part_str = f.stem.replace("part_", "").lstrip("0") or "0"
        up_info = uploaded.get(part_str)
        try:
            size = f.stat().st_size
        except OSError:
            size = 0
        clips.append(
            {
                "name": f.name,
                "path": str(f),
                "part": int(part_str) if part_str.isdigit() else 0,
                "size_bytes": size,
                "uploaded": up_info is not None,
                "youtube_url": up_info.get("url") if up_info else None,
                "title": up_info.get("title") if up_info else None,
            }
        )
    return {"output_dir": str(out_dir), "clips": clips}


class UIHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Keep console clean; only log errors if needed
        return

    def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if route == "/" or route == "/index.html":
            html = STATIC_INDEX.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if route == "/api/config":
            secrets_path = SCRIPT_DIR / "client_secrets.json"
            token_path = SCRIPT_DIR / "token.json"
            self._send_json(
                {
                    "project_dir": str(SCRIPT_DIR),
                    "has_client_secrets": secrets_path.is_file(),
                    "has_token": token_path.is_file(),
                    "status": JOB_MANAGER.snapshot(),
                }
            )
            return

        if route == "/api/status":
            self._send_json(JOB_MANAGER.snapshot())
            return

        if route == "/api/fs":
            path_arg = qs.get("path", [""])[0]
            only_dirs = qs.get("dirs", ["0"])[0] == "1"
            self._send_json(list_filesystem(path_arg, only_dirs=only_dirs))
            return

        if route == "/api/probe":
            path_arg = qs.get("path", [""])[0]
            try:
                info = probe_video_info(path_arg)
                self._send_json(info)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if route == "/api/clips":
            dir_arg = qs.get("dir", [""])[0]
            self._send_json(list_clips(dir_arg))
            return

        if route == "/api/video":
            path_arg = qs.get("path", [""])[0]
            self._stream_video_file(path_arg)
            return

        if route == "/api/stream":
            self._handle_sse()
            return

        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path

        if route == "/api/start":
            try:
                payload = self._read_json_body()
            except Exception as exc:
                self._send_json({"error": f"Invalid JSON: {exc}"}, status=HTTPStatus.BAD_REQUEST)
                return
            ok, msg = JOB_MANAGER.start(payload)
            if ok:
                self._send_json({"ok": True, "message": msg, "status": JOB_MANAGER.snapshot()})
            else:
                self._send_json({"ok": False, "error": msg}, status=HTTPStatus.BAD_REQUEST)
            return

        if route == "/api/stop":
            ok, msg = JOB_MANAGER.stop()
            self._send_json({"ok": ok, "message": msg})
            return

        if route == "/api/secrets":
            try:
                payload = self._read_json_body()
                content = payload.get("content", "")
                parsed_json = json.loads(content)
                if "installed" not in parsed_json and "web" not in parsed_json:
                    raise ValueError("JSON does not look like a Google OAuth client_secrets file.")
                (SCRIPT_DIR / "client_secrets.json").write_text(
                    json.dumps(parsed_json, indent=2), encoding="utf-8"
                )
                self._send_json({"ok": True, "has_client_secrets": True})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def _handle_sse(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        q = JOB_MANAGER.subscribe()
        try:
            init_payload = json.dumps({"type": "snapshot", **JOB_MANAGER.snapshot()})
            self.wfile.write(f"data: {init_payload}\n\n".encode("utf-8"))
            self.wfile.flush()

            while True:
                try:
                    event = q.get(timeout=15)
                    msg = f"data: {json.dumps(event)}\n\n".encode("utf-8")
                except queue.Empty:
                    msg = b": keepalive\n\n"
                self.wfile.write(msg)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            JOB_MANAGER.unsubscribe(q)

    def _stream_video_file(self, path_str: str) -> None:
        if not path_str:
            self._send_json({"error": "Missing path"}, status=HTTPStatus.BAD_REQUEST)
            return
        file_path = Path(path_str).expanduser().resolve()
        if not file_path.is_file() or file_path.suffix.lower() not in VIDEO_EXTENSIONS:
            self._send_json({"error": "Video not found"}, status=HTTPStatus.NOT_FOUND)
            return

        file_size = file_path.stat().st_size
        content_type = mimetypes.guess_type(str(file_path))[0] or "video/mp4"
        range_header = self.headers.get("Range")

        start = 0
        end = file_size - 1
        status = HTTPStatus.OK

        if range_header and range_header.startswith("bytes="):
            spec = range_header.replace("bytes=", "").split(",")[0].strip()
            parts = spec.split("-")
            if parts[0]:
                start = int(parts[0])
            if len(parts) > 1 and parts[1]:
                end = min(int(parts[1]), file_size - 1)
            if start >= file_size:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return
            status = HTTPStatus.PARTIAL_CONTENT

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.end_headers()

        try:
            with file_path.open("rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(description="Run the videoTrimmer local web UI.")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Port to listen on (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), UIHandler)
    url = f"http://{args.host}:{args.port}"
    print(f"[videoTrimmer UI] Running at {url}  (Press Ctrl+C to stop)")

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[videoTrimmer UI] Shutting down...")
        JOB_MANAGER.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
