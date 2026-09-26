#!/usr/bin/env bash
# Starts whisper.cpp's server (GPU/ROCm build) as the preferred transcription
# backend. The proxy tries this first for /audio/transcriptions and falls
# back to Qwen3-ASR (via the router) if it's not reachable - see proxy.py's
# try_whisper(). -l tr is just the default for a request that omits
# "language"; the app always sends one, which overrides this per-request.
set -euo pipefail
WHISPER_DIR="$HOME/whisper.cpp"
MODEL="$WHISPER_DIR/models/ggml-large-v3-turbo-q8_0.bin"
exec "$WHISPER_DIR/build-hip/bin/whisper-server" \
  --host 127.0.0.1 --port 8095 \
  -m "$MODEL" \
  -l tr
