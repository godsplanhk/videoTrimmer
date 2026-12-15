#!/usr/bin/env bash
set -euo pipefail

REPO="${VIDEOTRIMMER_REPO:-godsplanhk/videoTrimmer}"
BRANCH="${VIDEOTRIMMER_BRANCH:-main}"
INSTALL_DIR="${VIDEOTRIMMER_DIR:-${HOME}/videoTrimmer}"

echo "[videoTrimmer] Installing from https://github.com/${REPO} (${BRANCH}) into ${INSTALL_DIR}..."

if command -v git >/dev/null 2>&1; then
  if [[ -d "${INSTALL_DIR}/.git" ]]; then
    git -C "$INSTALL_DIR" pull --ff-only
  elif [[ -d "$INSTALL_DIR" ]]; then
    tmp_dir="$(mktemp -d)"
    trap 'rm -rf "$tmp_dir"' EXIT
    git clone --depth 1 --branch "$BRANCH" "https://github.com/${REPO}.git" "$tmp_dir/repo"
    cp -R "$tmp_dir/repo/." "$INSTALL_DIR/"
  else
    git clone --depth 1 --branch "$BRANCH" "https://github.com/${REPO}.git" "$INSTALL_DIR"
  fi
else
  tmp_dir="$(mktemp -d)"
  trap 'rm -rf "$tmp_dir"' EXIT
  curl -fsSL "https://github.com/${REPO}/archive/refs/heads/${BRANCH}.tar.gz" -o "$tmp_dir/src.tar.gz"
  tar -xzf "$tmp_dir/src.tar.gz" -C "$tmp_dir"
  mkdir -p "$INSTALL_DIR"
  cp -R "$tmp_dir"/videoTrimmer-*/* "$INSTALL_DIR/"
fi

chmod +x "${INSTALL_DIR}/setup_and_run.sh" "${INSTALL_DIR}/trim_and_upload.py" "${INSTALL_DIR}/ui.py"
exec "${INSTALL_DIR}/setup_and_run.sh" --install-system-deps --ui
