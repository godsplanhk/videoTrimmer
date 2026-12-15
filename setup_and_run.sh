#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${SCRIPT_DIR}/.venv"
REQ_FILE="${SCRIPT_DIR}/requirements.txt"
PY_SCRIPT="${SCRIPT_DIR}/trim_and_upload.py"
UI_SCRIPT="${SCRIPT_DIR}/ui.py"
DEPS_STAMP="${VENV_DIR}/.deps_sha256"

SETUP_ONLY=false
INSTALL_SYS_DEPS=false
RUN_UI=false
PASS_ARGS=()

for arg in "$@"; do
  case "$arg" in
    --setup-only)
      SETUP_ONLY=true
      ;;
    --install-system-deps)
      INSTALL_SYS_DEPS=true
      ;;
    --ui)
      RUN_UI=true
      ;;
    *)
      PASS_ARGS+=("$arg")
      ;;
  esac
done

log() {
  printf '[videoTrimmer] %s\n' "$*"
}

err() {
  printf '[videoTrimmer] ERROR: %s\n' "$*" >&2
}

find_host_python() {
  local candidate
  for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" --version >/dev/null 2>&1; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

resolve_venv_python() {
  if [[ -x "${VENV_DIR}/bin/python" ]]; then
    printf '%s\n' "${VENV_DIR}/bin/python"
  elif [[ -x "${VENV_DIR}/Scripts/python.exe" ]]; then
    printf '%s\n' "${VENV_DIR}/Scripts/python.exe"
  elif [[ -f "${VENV_DIR}/Scripts/python.exe" ]]; then
    printf '%s\n' "${VENV_DIR}/Scripts/python.exe"
  else
    return 1
  fi
}

install_system_deps() {
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update && sudo apt-get install -y ffmpeg python3 python3-venv
  elif command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y ffmpeg python3
  elif command -v pacman >/dev/null 2>&1; then
    sudo pacman -Sy --noconfirm ffmpeg python
  elif command -v brew >/dev/null 2>&1; then
    brew install ffmpeg python
  elif command -v winget >/dev/null 2>&1; then
    winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
  elif command -v choco >/dev/null 2>&1; then
    choco install ffmpeg -y
  elif command -v scoop >/dev/null 2>&1; then
    scoop install ffmpeg
  else
    err "Unsupported package manager. Please install ffmpeg and python3 manually."
    return 1
  fi
}

check_system_deps() {
  local missing=()
  command -v ffmpeg >/dev/null 2>&1 || missing+=("ffmpeg")
  command -v ffprobe >/dev/null 2>&1 || missing+=("ffprobe (part of ffmpeg)")
  HOST_PYTHON="$(find_host_python || true)"
  if [[ -z "$HOST_PYTHON" ]]; then
    missing+=("python3")
  fi

  if [[ ${#missing[@]} -gt 0 ]]; then
    if [[ "$INSTALL_SYS_DEPS" == "true" ]]; then
      log "Installing missing system dependencies: ${missing[*]}"
      install_system_deps
      HOST_PYTHON="$(find_host_python || true)"
      if [[ -z "$HOST_PYTHON" ]]; then
        err "Python still not found in PATH. Restart your terminal or install Python 3 manually."
        exit 1
      fi
    else
      err "Missing required system tools: ${missing[*]}"
      err "Install them manually or re-run with --install-system-deps."
      exit 1
    fi
  fi
}

setup_venv() {
  if [[ ! -d "$VENV_DIR" ]]; then
    log "Creating virtual environment in ${VENV_DIR}..."
    if command -v uv >/dev/null 2>&1; then
      uv venv "$VENV_DIR"
    else
      "$HOST_PYTHON" -m venv "$VENV_DIR"
    fi
  fi

  VENV_PYTHON="$(resolve_venv_python)" || {
    err "Could not find python executable inside ${VENV_DIR}."
    exit 1
  }

  local req_hash
  req_hash="$("$VENV_PYTHON" -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$REQ_FILE")"
  local current_hash=""
  if [[ -f "$DEPS_STAMP" ]]; then
    current_hash="$(tr -d '\r\n' < "$DEPS_STAMP")"
  fi

  if [[ "$req_hash" != "$current_hash" ]]; then
    log "Installing Python dependencies from ${REQ_FILE}..."
    if command -v uv >/dev/null 2>&1; then
      uv pip install --python "$VENV_PYTHON" -r "$REQ_FILE"
    else
      "$VENV_PYTHON" -m pip install --upgrade pip
      "$VENV_PYTHON" -m pip install -r "$REQ_FILE"
    fi
    printf '%s\n' "$req_hash" > "$DEPS_STAMP"
  fi
}

check_system_deps
setup_venv

if [[ "$SETUP_ONLY" == "true" ]]; then
  log "Environment ready at ${VENV_DIR}."
  exit 0
fi

if [[ "$RUN_UI" == "true" ]]; then
  exec "$VENV_PYTHON" "$UI_SCRIPT" "${PASS_ARGS[@]}"
fi

if [[ ${#PASS_ARGS[@]} -eq 0 ]]; then
  exec "$VENV_PYTHON" "$PY_SCRIPT" --help
fi

exec "$VENV_PYTHON" "$PY_SCRIPT" "${PASS_ARGS[@]}"
