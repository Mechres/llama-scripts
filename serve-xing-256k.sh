#!/usr/bin/env bash
# Direct single-model launch: Xing4.0-29B-A4B, Vulkan backend, full native
# 256K context. Same isolated worktree/build as serve-xing-128k.sh, and same
# port-8092 reasoning (router=8089, proxy=8090, whisper=8095). The router
# serves Xing4.0 at 128K by default (see models-preset.ini) - use this
# script directly when you specifically need the full window.
#
# Use this only when you actually need a huge window. VRAM headroom is thin
# at full context (~170MB free of 12.9GB - fine in testing, but a long real
# prompt's compute buffers could tip it into OOM). More importantly, a
# stress test with a ~18K-token prompt showed prefill throughput dropping
# from 132 tok/s to 70 tok/s and still falling - filling most of this
# window would take a very long time. Prefer serve-xing-128k.sh unless you
# specifically need >128K.
set -euo pipefail

BIN="$HOME/llama.cpp-xing/build-vulkan/bin/llama-server"
MODEL="$HOME/models/Xing4.0-29B-A4B-IQ3_M.gguf"

exec "$BIN" \
  --model "$MODEL" \
  --port 8092 \
  --api-key "sk-local" \
  -ngl 99 \
  --n-cpu-moe 10 \
  --load-mode none \
  -c 262144 \
  --cache-type-k q4_0 \
  --cache-type-v q4_0 \
  -fa on \
  -np 1 \
  -b 512 \
  -ub 512
