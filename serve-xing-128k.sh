#!/usr/bin/env bash
# Direct single-model launch: Xing4.0-29B-A4B, Vulkan backend, 128K context.
# Lives in a separate git worktree (~/llama.cpp-xing, branch pr-29141) since
# xing4_0 isn't in upstream llama.cpp yet.
#
# Xing4.0 is now also served through the router (serve-router.sh, which as
# of this build also runs on this same Vulkan binary - see its own comment)
# under model name "Xing4.0-29B-A4B-IQ3_M", so pi can reach it normally.
# This script is for quick manual sessions outside pi/the router, same idea
# as serve-rvn.sh - port 8092 to stay clear of router (8089)/proxy (8090)/
# whisper (8095).
#
# 128K is the settled default: leaves ~1.1GB VRAM headroom on the 6700 XT
# (12GB card) and keeps prompt-processing throughput reasonable. The full
# 256K native context (serve-xing-256k.sh) fits in VRAM too, but a stress
# test showed prefill speed degrading hard well before the window fills
# (132 tok/s at 2K tokens -> 70 tok/s by 18K, still climbing) - usable for
# short-to-medium prompts, impractical for genuinely long ones.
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
  -c 131072 \
  --cache-type-k q4_0 \
  --cache-type-v q4_0 \
  -fa on \
  -np 1 \
  -b 512 \
  -ub 512
