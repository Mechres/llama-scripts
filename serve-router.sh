#!/usr/bin/env bash
# Router mode: exposes the whole $HOME/models folder, model chosen per-request.
# This is what pi needs to see all your models.
set -euo pipefail

# Vulkan build (not HIP): HIP compute contexts on this GPU don't time-share
# with the desktop compositor properly and made the whole machine unusable
# while a model was loaded/running. Vulkan shares the GPU the same way the
# compositor itself does, so it doesn't have that problem. This binary lives
# in a separate worktree (~/llama.cpp-xing, branch pr-29141) because it also
# carries not-yet-upstreamed support for the Xing4.0 architecture; it's a
# superset of what the old build-hip binary had (same router/model features,
# ~190 more upstream commits, plus xing4_0), so it's a safe drop-in for the
# existing models too. Old HIP binary untouched at build-hip.bak-path below
# if a rollback is ever needed: ~/llama.cpp/build-hip/bin/llama-server
BIN="$HOME/llama.cpp-xing/build-vulkan/bin/llama-server"
MODELS_DIR="$HOME/models"
PRESET="$HOME/models/models-preset.ini"

# No -ngl here (deliberately): llama.cpp's own fit-params logic (on by
# default) auto-computes the right number of GPU layers for whatever VRAM is
# actually free, but only when -ngl is left unset. Forcing 99 here for every
# model disabled that for all of them - found because RVN (dense 27B,
# IQ2_S) was overflowing ~11GB into slow GTT (system RAM over PCIe) instead
# of getting a clean partial GPU/CPU split, which is what caused its speed
# collapsing hard past ~5K context. Qwen3.8-27B-UD-IQ2_S is the same size
# class and likely had the same problem. Small models (minicpm5, Ornith,
# LFM2.5, Qwopus3.5, Qwen3-ASR) fit fully in VRAM regardless, so auto-fit
# just puts all their layers on GPU anyway - no behavior change for those.
# Xing4.0 forces n-gpu-layers=99 back on in its own preset section, since
# its MoE offload (--n-cpu-moe) needs full-layer GPU placement rather than
# fit-params' proportional layer trim.
exec "$BIN" \
  --host 0.0.0.0 \
  --models-dir "$MODELS_DIR" \
  --models-preset "$PRESET" \
  --port 8089 \
  --api-key "sk-local"
