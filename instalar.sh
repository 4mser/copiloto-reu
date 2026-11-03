#!/usr/bin/env bash
# Instala lo necesario para el copiloto en un Mac con Apple Silicon.
set -euo pipefail
cd "$(dirname "$0")"

verde() { printf "\033[32m%s\033[0m\n" "$1"; }
rojo()  { printf "\033[31m%s\033[0m\n" "$1"; }

[[ "$(uname)" == "Darwin" ]] || { rojo "Este copiloto es para macOS."; exit 1; }
[[ "$(uname -m)" == "arm64" ]] || echo "Aviso: sin Apple Silicon la transcripción será más lenta."

command -v brew >/dev/null || { rojo "Falta Homebrew: https://brew.sh"; exit 1; }

verde "1/4 · whisper.cpp y ffmpeg"
brew list whisper-cpp >/dev/null 2>&1 || brew install whisper-cpp
brew list ffmpeg      >/dev/null 2>&1 || brew install ffmpeg

verde "2/4 · Python 3.10 o superior"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
  || { rojo "Necesita Python 3.10+ (brew install python)"; exit 1; }

verde "3/4 · Modelo de transcripción (large-v3-turbo, ~550 MB)"
mkdir -p modelos
M=modelos/ggml-large-v3-turbo-q5_0.bin
if [[ ! -s "$M" ]]; then
  curl -L --fail -o "$M.part" \
    "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin"
  mv "$M.part" "$M"
fi
if [[ "${1:-}" == "--grande" && ! -s modelos/ggml-large-v3.bin ]]; then
  echo "Descargando también large-v3 completo (~3 GB)…"
  curl -L --fail -o modelos/ggml-large-v3.bin.part \
    "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3.bin"
  mv modelos/ggml-large-v3.bin.part modelos/ggml-large-v3.bin
fi

verde "4/4 · Claude Code"
if command -v claude >/dev/null; then
  echo "claude encontrado: $(claude --version)"
else
  rojo "Falta Claude Code. Instálelo (https://claude.com/claude-code) y ejecute 'claude' una vez para iniciar sesión."
fi

[[ -f ajustes.json ]] || cp ajustes.ejemplo.json ajustes.json

verde "Listo."
cat <<TXT

Siguientes pasos:
  1. Ponga su nombre en ajustes.json.
  2. Complete contexto.md y deje material extra en material/.
  3. python3 copiloto.py --preparar
  4. python3 copiloto.py
La primera vez macOS pedirá permiso de micrófono para la Terminal: acéptelo.
TXT
