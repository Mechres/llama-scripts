#!/usr/bin/env bash
# Direct single-model launch: just RVN, no router/pi folder scan needed.
# Faster to start, use this for quick manual sessions outside pi.
set -euo pipefail

BIN="$HOME/llama.cpp/build-hip/bin/llama-server"
MODEL="$HOME/models/RVN-IQ2_S-mtp.gguf"

exec "$BIN" \
  --model "$MODEL" \
  --port 8089 \
  --api-key "sk-local" \
  -ngl 99 \
  -c 65536 \
  --cache-type-k q4_0 \
  --cache-type-v q4_0 \
  -fa on \
  -np 1 \
  -b 512 \
  -ub 512 \
  --spec-type draft-mtp
